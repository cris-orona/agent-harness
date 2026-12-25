"""agent-bus starter: the automatic start of one free initiative item when no session works on the initiative.

No test may start a real session: every test replaces the spawn function, and a guard fails the test when anything
calls subprocess with `tmux` or `claude`."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402
from _phone import Phone  # noqa: E402
import contextlib, importlib.machinery, importlib.util, io, json, shlex, subprocess, tempfile, time, unittest
from datetime import datetime, timedelta, timezone
from unittest import mock
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / 'bin/agent-bus'
loader = importlib.machinery.SourceFileLoader('agent_bus_starter', str(PATH))
spec = importlib.util.spec_from_loader('agent_bus_starter', loader)
bus = importlib.util.module_from_spec(spec)
loader.exec_module(bus)


def sid(ch):
    return ch * 8 + '-0000-0000-0000-' + '0' * 12
A, B = sid('a'), sid('b')

_real_run, _real_popen = subprocess.run, subprocess.Popen


def _argv_text(a, k):
    args = a[0] if a else k.get('args')
    return args if isinstance(args, str) else ' '.join(str(x) for x in (args or []))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {
            'AGENT_BUS_DB': os.path.join(self.tmp.name, 'bus.db'),
            'AGENT_BUS_STATE_DIR': self.tmp.name,
            'AGENT_BUS_CONFIG_DIR': os.path.join(self.tmp.name, 'config'),
            'AGENT_BUS_USAGE_FILE': os.path.join(self.tmp.name, 'usage.json'),
            'AGENT_BUS_NO_MOVE': '1',
            'AGENT_BUS_ROUTER_HOST': 'local',
            'AGENT_BUS_STARTER_DRY': '',
        })
        self.env.start()
        self.forbidden = []

        def guard_run(*a, **k):
            text = _argv_text(a, k)
            if 'tmux' in text or 'claude ' in text or text.endswith('claude'):
                self.forbidden.append(text)
                raise AssertionError('test reached a real session start: ' + text)
            return _real_run(*a, **k)

        def guard_popen(*a, **k):
            text = _argv_text(a, k)
            if 'tmux' in text or 'claude ' in text:
                self.forbidden.append(text)
                raise AssertionError('test reached a real session start: ' + text)
            return _real_popen(*a, **k)
        self.guards = [mock.patch.object(bus.subprocess, 'run', guard_run),
                       mock.patch.object(bus.subprocess, 'Popen', guard_popen)]
        for g in self.guards:
            g.start()
        self.spawns = []
        self.spawn_ok = True
        self.saved_spawn = bus.starter_spawn

        def fake_spawn(c, new, text, cwd, tier=None):
            self.spawns.append({'sid': new, 'text': text, 'cwd': cwd, 'tier': tier})
            return (True, 'started') if self.spawn_ok else (False, 'tmux failed')
        bus.starter_spawn = fake_spawn
        self.c = bus.connect()
        for s in (A, B):
            with self.c:
                bus.touch(self.c, s)
        bus.initiative_set(self.c, 'alpha', None, title='Alpha')
        bus.initiative_set(self.c, 'beta', None, title='Beta')
        self.set_on()
        self.usage(10)  # a fresh low reading: an unknown reading blocks every start

    def tearDown(self):
        bus.starter_spawn = self.saved_spawn
        self.c.close()
        for g in self.guards:
            g.stop()
        self.env.stop()
        self.tmp.cleanup()
        self.assertEqual(self.forbidden, [])

    # helpers
    def set_on(self, on=True, **kw):
        d = os.environ['AGENT_BUS_CONFIG_DIR']
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, 'starter.json'), 'w') as fh:
            json.dump(dict({'on': on}, **kw), fh)

    def usage(self, pct, age_s=60, name='acc'):
        at = int(time.time()) - age_s
        with open(os.environ['AGENT_BUS_USAGE_FILE'], 'w') as fh:
            json.dump({'live': {'name': name, 'at': at},
                       'accounts': {name: {'seven_day': {'pct': pct, 'resets': int(time.time()) + 86400, 'at': at}}}}, fh)

    def add(self, slug, title, lane='small', tier=''):
        return bus.item_add(self.c, slug, title, 'test', lane=lane, tier=tier)['id']

    def item(self, iid):
        return dict(self.c.execute('SELECT * FROM initiative_items WHERE id=?', (iid,)).fetchone())

    def who(self, iid):
        return {d['id']: d['who'] for d in bus.item_rows(self.c, self.item(iid)['slug'])}[iid]

    def tick(self):
        return bus.starter_tick(self.c)

    def end(self, s):
        with self.c:
            self.c.execute('UPDATE sessions SET ended_at=? WHERE session_id=?', (bus.now(), s))

    def events(self, typ):
        return [dict(r) for r in self.c.execute('SELECT * FROM events WHERE type=? ORDER BY rowid', (typ,))]


class PhoneTest(Base):
    def setUp(self):
        super().setUp()
        self.phone, self.t = Phone(), 1e9
        p = mock.patch.object(bus, 'harness_alarm', lambda k, t='', x='', wait=True, repeat_min=None, end=False:
                              self.assertIs(wait, False) or self.phone.call(k, t, repeat_min, end=end, now=self.t))
        p.start()
        self.addCleanup(p.stop)

    def push(self, why, at):
        self.t = 1e9 + at
        bus.starter_push(why, self.t)
        return [r[0] for r in self.phone.rang]

    def test_weekly_limit_rings_once_and_again_after_a_new_stop(self):
        self.usage(99)
        self.assertEqual(self.tick()['blocked_by'], 'weekly')
        self.tick()
        self.assertEqual([r[0] for r in self.phone.rang], ['agent-bus:starter:weekly'])
        self.usage(10)
        self.tick()
        self.t += 3600
        self.usage(99)
        self.tick()
        self.assertEqual(len(self.phone.rang), 2)

    def test_a_push_that_failed_goes_again_at_the_next_tick(self):
        self.phone.ok = False
        self.push('weekly', 0)
        self.phone.ok = True
        self.assertEqual(len(self.push('weekly', 60)), 2)
        self.assertEqual(len(self.push('weekly', 120)), 2)

    def test_off_and_daily_do_not_ring(self):
        for why in ('off', 'daily', 'host', None):
            bus.starter_push(why)
        self.assertEqual(self.phone.calls, [])

    def test_unknown_usage_rings_only_after_30_min(self):
        for at in (0, 600, 1799):
            self.assertEqual(self.push('weekly-unknown', at), [])
        for at in (1800, 1900, 80000):
            self.assertEqual(len(self.push('weekly-unknown', at)), 1)
        self.assertEqual(len(self.push('weekly-unknown', 1800 + 86400)), 2)
        self.assertEqual(self.push('unregistered', 90000)[-1], 'agent-bus:starter:unregistered')


class GuardTest(Base):
    def test_off_starts_nothing(self):
        self.add('alpha', 'one')
        self.set_on(False)
        r = self.tick()
        self.assertIsNone(r['started'])
        self.assertEqual(r['blocked_by'], 'off')
        self.assertEqual(self.spawns, [])

    def test_missing_settings_file_is_off(self):
        self.add('alpha', 'one')
        os.remove(os.path.join(os.environ['AGENT_BUS_CONFIG_DIR'], 'starter.json'))
        self.assertEqual(self.tick()['blocked_by'], 'off')
        self.assertEqual(self.spawns, [])

    def test_not_router_host_starts_nothing(self):
        self.add('alpha', 'one')
        with mock.patch.dict(os.environ, {'AGENT_BUS_ROUTER_HOST': 'server'}):
            r = self.tick()
        self.assertEqual(r['blocked_by'], 'host')
        self.assertEqual(self.spawns, [])

    def test_daily_limit_reached_starts_nothing(self):
        self.set_on(True, max_per_day=2)
        for t in ('one', 'two', 'three'):
            self.add('alpha', t)
        self.assertIsNotNone(self.tick()['started'])
        self.end(self.spawns[-1]['sid'])
        self.assertIsNotNone(self.tick()['started'])
        self.end(self.spawns[-1]['sid'])
        r = self.tick()
        self.assertIsNone(r['started'])
        self.assertEqual(r['blocked_by'], 'daily')
        self.assertEqual(len(self.spawns), 2)

    def test_weekly_85_blocks(self):
        self.add('alpha', 'one')
        self.usage(85)
        r = self.tick()
        self.assertEqual(r['blocked_by'], 'weekly')
        self.assertEqual(self.spawns, [])

    def test_weekly_84_starts(self):
        self.add('alpha', 'one')
        self.usage(84)
        self.assertIsNotNone(self.tick()['started'])
        self.assertEqual(len(self.spawns), 1)

    def test_usage_missing_blocks_as_weekly_unknown(self):
        self.add('alpha', 'one')
        os.remove(os.environ['AGENT_BUS_USAGE_FILE'])
        r = self.tick()
        self.assertIsNone(r['started'])
        self.assertEqual(r['blocked_by'], 'weekly-unknown')
        self.assertEqual(self.spawns, [])
        st = bus.starter_status(self.c)
        self.assertIsNone(st['weekly_pct'])
        self.assertEqual(st['blocked_by'], 'weekly-unknown')
        text = bus.starter_status_text(st)
        self.assertIn('desconocido', text)
        self.assertIn('no pude leer el límite semanal: no arranco', text)

    def test_usage_older_than_two_hours_is_unknown_and_blocks(self):
        self.add('alpha', 'one')
        self.usage(10, age_s=3 * 3600)
        r = self.tick()
        self.assertIsNone(r['started'])
        self.assertEqual(r['blocked_by'], 'weekly-unknown')
        self.assertIsNone(bus.starter_status(self.c)['weekly_pct'])


class CandidateTest(Base):
    def test_github_mirrored_item_is_never_started(self):
        bus.item_sync_mirror(self.c, 'alpha', [{'source_ref': 'o/r#1', 'title': '#1 x', 'state': 'open'}], 'test')
        self.tick()
        self.assertEqual(self.spawns, [])
        self.assertEqual(self.events('starter-start'), [])
        self.add('alpha', 'native')
        self.tick()
        self.assertEqual(len(self.spawns), 1)

    def test_one_start_per_tick(self):
        self.add('alpha', 'a1')
        self.add('beta', 'b1')
        self.tick()
        self.assertEqual(len(self.spawns), 1)
        self.assertEqual(len(self.events('starter-start')), 1)

    def test_initiative_with_live_session_is_skipped(self):
        a1 = self.add('alpha', 'a1')
        b1 = self.add('beta', 'b1')
        bus.initiative_set(self.c, 'alpha', A, join=True)
        r = self.tick()
        self.assertEqual(r['started']['slug'], 'beta')
        self.assertEqual(r['started']['item'], b1)
        self.assertEqual(self.who(a1), 'free')

    def test_parked_session_does_not_block(self):
        self.add('alpha', 'a1')
        bus.initiative_set(self.c, 'alpha', A, join=True)
        with self.c:
            self.c.execute('UPDATE sessions SET parked_at=?, ended_at=? WHERE session_id=?', (bus.now(), bus.now(), A))
        self.assertEqual(self.tick()['started']['slug'], 'alpha')

    def test_paused_initiative_is_skipped(self):
        self.add('alpha', 'a1')
        b1 = self.add('beta', 'b1')
        bus.initiative_set(self.c, 'alpha', None, state='paused')
        self.assertEqual(self.tick()['started']['item'], b1)

    def test_started_session_holds_the_item(self):
        a1 = self.add('alpha', 'a1')
        self.tick()
        new = self.spawns[0]['sid']
        it = self.item(a1)
        self.assertEqual(it['holder'], new)
        self.assertEqual(it['state'], 'doing')
        self.assertEqual(self.who(a1), 'agent')
        row = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (new,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row['host'], bus.SERVER_LABEL)
        self.assertIn(new, [x['session_id'] for x in [d for d in bus.initiative_list(self.c) if d['slug'] == 'alpha'][0]['live']])

    def test_second_tick_does_not_start_the_same_initiative_again(self):
        self.add('alpha', 'a1')
        self.add('alpha', 'a2')
        self.tick()
        r = self.tick()
        self.assertIsNone(r['started'])
        self.assertEqual(len(self.spawns), 1)

    def test_item_started_today_is_not_started_again_after_noresult(self):
        a1 = self.add('alpha', 'a1')
        a2 = self.add('alpha', 'a2')
        self.tick()
        self.end(self.spawns[0]['sid'])
        r = self.tick()  # closes a1 as no result, then starts a2
        self.assertEqual(self.who(a1), 'free')
        self.assertEqual(r['started']['item'], a2)
        self.assertEqual(len(self.spawns), 2)

    def test_spawn_failure_releases_the_item_and_counts(self):
        self.set_on(True, max_per_day=1)
        a1 = self.add('alpha', 'a1')
        self.add('alpha', 'a2')
        self.spawn_ok = False
        r = self.tick()
        self.assertIsNone(r['started'])
        self.assertEqual(self.who(a1), 'free')
        self.assertEqual(self.item(a1)['holder'], '')
        self.assertEqual(len(self.events('starter-fail')), 1)
        self.spawn_ok = True
        r = self.tick()
        self.assertEqual(r['blocked_by'], 'daily')
        self.assertEqual(len(self.spawns), 1)
        s = self.c.execute('SELECT ended_at FROM sessions WHERE session_id=?', (self.spawns[0]['sid'],)).fetchone()
        self.assertTrue(s['ended_at'])

    def test_dry_run_spawn_does_not_reach_tmux(self):
        bus.starter_spawn = self.saved_spawn
        a1 = self.add('alpha', 'a1')
        with mock.patch.dict(os.environ, {'AGENT_BUS_STARTER_DRY': '1', 'AGENT_TASK_MODEL': ''}), \
                mock.patch.object(bus, 'ssh', side_effect=AssertionError('ssh in dry run')):
            r = self.tick()
        self.assertIsNone(r['started'])
        fail = self.events('starter-fail')
        self.assertEqual(len(fail), 1)
        self.assertIn('dry run', json.loads(fail[0]['data'])['why'])
        self.assertIn('new-session', json.loads(fail[0]['data'])['why'])
        self.assertEqual(self.who(a1), 'free')


class CloseTest(Base):
    def test_noresult_written_once_and_item_released(self):
        a1 = self.add('alpha', 'a1')
        self.set_on(True, max_per_day=1)
        self.tick()
        new = self.spawns[0]['sid']
        self.end(new)
        for _ in range(3):
            self.tick()
        nr = self.events('starter-noresult')
        self.assertEqual(len(nr), 1)
        self.assertEqual(nr[0]['session_id'], new)
        self.assertEqual(self.events('starter-result'), [])
        self.assertEqual(self.who(a1), 'free')
        self.assertEqual(self.item(a1)['holder'], '')

    def test_result_written_once_when_item_done(self):
        a1 = self.add('alpha', 'a1')
        self.set_on(True, max_per_day=1)
        self.tick()
        new = self.spawns[0]['sid']
        with self.c:
            bus.item_write(self.c, a1, new, state='done', done_at=bus.now())
        self.end(new)
        for _ in range(3):
            self.tick()
        self.assertEqual(len(self.events('starter-result')), 1)
        self.assertEqual(self.events('starter-noresult'), [])
        self.assertEqual(self.item(a1)['state'], 'done')

    def test_result_when_item_has_a_wait_and_session_parked(self):
        a1 = self.add('alpha', 'a1')
        self.tick()
        new = self.spawns[0]['sid']
        with self.c:
            bus.item_write(self.c, a1, new, waits_on='Laura', wait_kind='person', wait_since=bus.now())
            self.c.execute('UPDATE sessions SET parked_at=?, ended_at=? WHERE session_id=?', (bus.now(), bus.now(), new))
        self.tick()
        self.assertEqual(len(self.events('starter-result')), 1)
        self.assertEqual(self.item(a1)['holder'], new)

    def test_live_started_session_is_not_closed(self):
        self.add('alpha', 'a1')
        self.tick()
        self.tick()
        self.assertEqual(self.events('starter-noresult') + self.events('starter-result'), [])

    def old_start(self, hours):
        """A started session `hours` ago that ended, with no closing event; returns (item, session)."""
        a1 = self.add('alpha', 'a1')
        new = sid('c')
        at = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime('%Y-%m-%dT%H:%M:%SZ')
        with self.c:
            bus.touch(self.c, new)
        bus.item_take(self.c, a1, new)
        taken = self.item(a1)['updated_at']
        with self.c:
            self.c.execute("INSERT INTO events VALUES(?,?,?,?)", (at, new, 'starter-start',
                           json.dumps({'slug': 'alpha', 'item': a1, 'taken_at': taken, 'tmux': 'task-wcccccccc'})))
        self.end(new)
        return a1, new

    def test_yesterday_start_is_closed_too(self):
        a1, _ = self.old_start(30)
        self.set_on(True, max_per_day=0)
        self.tick()
        self.assertEqual(len(self.events('starter-noresult')), 1)
        self.assertEqual(self.who(a1), 'free')

    def test_start_two_days_ago_is_closed(self):
        a1, _ = self.old_start(50)
        self.set_on(True, max_per_day=0)
        self.tick()
        self.assertEqual(len(self.events('starter-noresult')), 1)
        self.assertEqual(self.who(a1), 'free')

    def test_close_runs_while_off(self):
        a1, _ = self.old_start(1)
        self.set_on(False)
        r = self.tick()
        self.assertEqual(r['blocked_by'], 'off')
        self.assertEqual(len(self.events('starter-noresult')), 1)
        self.assertEqual(self.who(a1), 'free')

    def test_close_runs_when_weekly_blocks(self):
        self.old_start(1)
        self.usage(90)
        r = self.tick()
        self.assertEqual(r['blocked_by'], 'weekly')
        self.assertEqual(len(self.events('starter-noresult')), 1)
        self.assertEqual(self.spawns, [])

    def test_no_close_on_a_host_that_is_not_the_router(self):
        self.old_start(1)
        with mock.patch.dict(os.environ, {'AGENT_BUS_ROUTER_HOST': 'server'}):
            self.assertEqual(self.tick()['blocked_by'], 'host')
        self.assertEqual(self.events('starter-noresult'), [])

    def test_edit_or_move_by_another_session_is_not_a_result(self):
        a1 = self.add('alpha', 'a1')
        self.add('alpha', 'a2')
        self.set_on(True, max_per_day=1)
        self.tick()
        new = self.spawns[0]['sid']
        # the take 1 s earlier: an `updated_at != taken_at` rule would see the edit below as a change
        st = self.events('starter-start')[0]
        d = json.loads(st['data'])
        d['taken_at'] = (datetime.strptime(d['taken_at'], '%Y-%m-%dT%H:%M:%SZ') - timedelta(seconds=1)).strftime(
            '%Y-%m-%dT%H:%M:%SZ')
        with self.c:
            self.c.execute("UPDATE events SET data=? WHERE session_id=? AND type='starter-start'", (json.dumps(d), new))
            bus.item_write(self.c, a1, B, title='a1 edited')
        self.assertNotEqual(self.item(a1)['updated_at'], d['taken_at'])
        with self.c:
            bus.item_move(self.c, a1, B, last=True)
        self.end(new)
        self.tick()
        self.assertEqual(len(self.events('starter-noresult')), 1)
        self.assertEqual(self.events('starter-result'), [])
        it = self.item(a1)
        self.assertEqual((it['state'], it['holder'] or ''), ('open', ''))
        self.assertEqual(self.who(a1), 'free')

    def test_holder_released_by_itself_is_noresult_and_clean(self):
        a1 = self.add('alpha', 'a1')
        self.set_on(True, max_per_day=1)
        self.tick()
        new = self.spawns[0]['sid']
        with self.c:
            bus.item_write(self.c, a1, new, holder='', state='doing')
        self.end(new)
        self.tick()
        self.assertEqual(len(self.events('starter-noresult')), 1)
        it = self.item(a1)
        self.assertEqual((it['state'], it['holder'] or ''), ('open', ''))

    def test_handoff_of_started_session_is_a_result_and_item_follows(self):
        a1 = self.add('alpha', 'a1')
        self.set_on(True, max_per_day=1)
        self.tick()
        new = self.spawns[0]['sid']
        succ = 'c' * 8 + '-0000-0000-0000-' + '0' * 12
        with self.c:
            bus.item_write(self.c, a1, new, state='doing')
        code, msg = bus.handoff(self.c, new, 'x', 'n', new_sid=succ, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)
        self.tick()
        self.assertEqual(len(self.events('starter-result')), 1)
        self.assertEqual(self.events('starter-noresult'), [])
        it = self.item(a1)
        self.assertEqual((it['holder'], it['state']), (succ, 'doing'))

    def test_other_holder_is_a_result(self):
        a1 = self.add('alpha', 'a1')
        self.set_on(True, max_per_day=1)
        self.tick()
        new = self.spawns[0]['sid']
        with self.c:
            bus.item_write(self.c, a1, B, holder=B)
        self.end(new)
        self.tick()
        self.assertEqual(len(self.events('starter-result')), 1)
        self.assertEqual(self.item(a1)['holder'], B)


class NeverRegisteredTest(Base):
    def setUp(self):
        super().setUp()
        self.kills = []
        self.saved_kill = bus.starter_kill_tmux
        bus.starter_kill_tmux = lambda name, s: self.kills.append(name) or True

    def tearDown(self):
        bus.starter_kill_tmux = self.saved_kill
        super().tearDown()

    def start_and_age(self, minutes):
        a1 = self.add('alpha', 'a1')
        self.set_on(True, max_per_day=1)
        self.tick()
        new = self.spawns[0]['sid']
        old = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime('%Y-%m-%dT%H:%M:%SZ')
        with self.c:
            self.c.execute("UPDATE events SET at=? WHERE session_id=? AND type='starter-start'", (old, new))
            self.c.execute("UPDATE sessions SET started_at=?, last_seen=? WHERE session_id=?", (old, old, new))
            bus.claim(self.c, 'branch', 'repo:x', new, 'primary')
        return a1, new

    def test_never_registered_after_ten_minutes_is_closed_and_killed(self):
        a1, new = self.start_and_age(11)
        self.tick()
        nr = self.events('starter-noresult')
        self.assertEqual(len(nr), 1)
        self.assertEqual(json.loads(nr[0]['data'])['reason'], 'never-registered')
        self.assertEqual(self.kills, ['task-w' + new[:8]])
        self.assertTrue(bus.starter_session_row(self.c, new)['ended_at'])
        self.assertEqual(self.who(a1), 'free')
        open_claims = self.c.execute('SELECT COUNT(*) AS n FROM claims WHERE session_id=? AND released_at IS NULL',
                                     (new,)).fetchone()['n']
        self.assertEqual(open_claims, 0)
        self.tick()
        self.assertEqual(len(self.kills), 1)

    def test_young_start_is_not_closed(self):
        self.start_and_age(5)
        self.tick()
        self.assertEqual(self.events('starter-noresult'), [])
        self.assertEqual(self.kills, [])

    def test_registered_session_is_not_closed(self):
        _, new = self.start_and_age(11)
        with self.c:
            self.c.execute("INSERT INTO events VALUES(?,?,?,?)", (bus.now(), new, 'start', '{"source": "startup"}'))
        self.tick()
        self.assertEqual(self.events('starter-noresult'), [])
        self.assertEqual(self.kills, [])

    def test_kill_uses_only_the_stored_exact_name(self):
        calls = []
        s = 'abcdef12-0000-0000-0000-000000000000'
        with mock.patch.object(bus, 'ssh', side_effect=lambda cmd, timeout=40: calls.append(cmd) or (0, '')):
            self.saved_kill('task-wabcdef12', s)
            self.assertFalse(self.saved_kill('main; rm -rf ~', s))
        self.assertEqual(len(calls), 1)
        self.assertIn("kill-session -t =task-wabcdef12", calls[0])

    def test_kill_refuses_the_name_of_another_session(self):
        calls = []
        with mock.patch.object(bus, 'ssh', side_effect=lambda cmd, timeout=40: calls.append(cmd) or (0, '')):
            self.assertFalse(self.saved_kill('task-wabcdef12', A))
            self.assertFalse(self.saved_kill('task-w' + B[:8], A))
        self.assertEqual(calls, [])

    def test_close_does_not_kill_a_stored_name_of_another_session(self):
        _, new = self.start_and_age(11)
        st = self.events('starter-start')[0]
        d = dict(json.loads(st['data']), tmux='task-w' + B[:8])
        with self.c:
            self.c.execute("UPDATE events SET data=? WHERE session_id=? AND type='starter-start'", (json.dumps(d), new))
        calls = []
        bus.starter_kill_tmux = self.saved_kill
        with mock.patch.object(bus, 'ssh', side_effect=lambda cmd, timeout=40: calls.append(cmd) or (0, '')):
            self.tick()
        self.assertEqual(calls, [])
        self.assertEqual(len(self.events('starter-noresult')), 1)

    def test_touch_after_the_insert_is_still_never_registered(self):
        # starter_start inserts the row at t; item_take -> touch writes a later last_seen; the event comes after
        a1, new = self.start_and_age(11)
        ev = self.events('starter-start')[0]['at']
        before = (datetime.strptime(ev, '%Y-%m-%dT%H:%M:%SZ') - timedelta(seconds=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
        with self.c:
            self.c.execute("UPDATE sessions SET started_at=?, last_seen=? WHERE session_id=?", (before, ev, new))
        self.tick()
        nr = self.events('starter-noresult')
        self.assertEqual(len(nr), 1)
        self.assertEqual(json.loads(nr[0]['data'])['reason'], 'never-registered')
        self.assertEqual(self.kills, ['task-w' + new[:8]])
        self.assertEqual(self.who(a1), 'free')

    def test_last_seen_after_the_start_event_is_not_closed(self):
        _, new = self.start_and_age(11)
        ev = self.events('starter-start')[0]['at']
        later = (datetime.strptime(ev, '%Y-%m-%dT%H:%M:%SZ') + timedelta(seconds=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
        with self.c:
            self.c.execute("UPDATE sessions SET last_seen=? WHERE session_id=?", (later, new))
        self.tick()
        self.assertEqual(self.events('starter-noresult') + self.events('starter-result'), [])
        self.assertEqual(self.kills, [])

    def test_never_registered_close_stops_starts_for_the_day(self):
        _, new = self.start_and_age(11)
        self.add('beta', 'b1')
        self.set_on(True, max_per_day=5)
        r = self.tick()
        self.assertEqual(len(r['closed']), 1)
        self.assertIsNone(r['started'])
        self.assertEqual(r['blocked_by'], 'unregistered')
        self.assertEqual(len(self.spawns), 1)
        self.assertEqual(self.tick()['blocked_by'], 'unregistered')
        st = bus.starter_status(self.c)
        self.assertEqual(st['blocked_by'], 'unregistered')
        self.assertIsNone(st['next'])
        self.assertIn('hoy una sesión arrancada no se registró: no arranco más hoy', bus.starter_status_text(st))
        with self.c:
            bus.starter_switch(self.c, True, A)  # `starter on` does not clear it
        self.assertEqual(self.tick()['blocked_by'], 'unregistered')
        self.assertEqual(len(self.spawns), 1)

    def test_never_registered_close_of_yesterday_does_not_block(self):
        self.add('beta', 'b1')
        self.set_on(True, max_per_day=5)
        y = (datetime.strptime(bus.starter_day_start(), '%Y-%m-%dT%H:%M:%SZ') - timedelta(hours=1)).strftime(
            '%Y-%m-%dT%H:%M:%SZ')
        with self.c:
            self.c.execute("INSERT INTO events VALUES(?,?,?,?)", (y, sid('e'), 'starter-noresult',
                           json.dumps({'slug': 'alpha', 'item': 999, 'reason': 'never-registered'})))
        r = self.tick()
        self.assertIsNone(r['blocked_by'])
        self.assertEqual(r['started']['slug'], 'beta')


class PromptTest(Base):
    def test_prompt_names_item_and_commands(self):
        a1 = self.add('alpha', 'Fix the export')
        with self.c:
            bus.item_write(self.c, a1, 'test', ref='nexus#12')
        self.tick()
        t = self.spawns[0]['text']
        for part in ('alpha', 'Alpha', str(a1), 'Fix the export', 'nexus#12', 'agent-bus initiative show alpha',
                     'agent-bus initiative items alpha', f'agent-bus initiative item done {a1}', 'item wait',
                     'polar report', 'Resultado:'):
            self.assertIn(part, t)
        self.assertNotIn('design page', t)

    def test_large_lane_prompt_has_design_page_sentence(self):
        self.add('alpha', 'Big flow', lane='large')
        self.tick()
        self.assertIn('This is large work: put the design page on one decision card first, build as a draft PR, and '
                      'never merge before the owner approves the card', self.spawns[0]['text'])

    def test_start_dir_is_work_default(self):
        self.add('alpha', 'a1')
        self.tick()
        self.assertEqual(self.spawns[0]['cwd'], os.path.join(os.path.expanduser('~'), 'work'))


class StatusTest(Base):
    def test_status_json_fields(self):
        self.set_on(True, max_per_day=3, weekly_stop_pct=80)
        self.usage(41)
        a1 = self.add('alpha', 'a1')
        b1 = self.add('beta', 'b1')
        st = bus.starter_status(self.c)
        self.assertEqual(set(st), {'on', 'max_per_day', 'starts_today', 'weekly_pct', 'weekly_stop_pct', 'blocked_by',
                                   'last_start', 'next'})
        self.assertEqual((st['on'], st['max_per_day'], st['starts_today'], st['weekly_pct'], st['weekly_stop_pct'],
                          st['blocked_by'], st['last_start']), (True, 3, 0, 41, 80, None, None))
        self.assertEqual(st['next'], {'slug': 'alpha', 'item': a1, 'title': 'a1'})
        self.tick()
        st = bus.starter_status(self.c)
        self.assertEqual(st['starts_today'], 1)
        ls = st['last_start']
        self.assertEqual((ls['slug'], ls['item'], ls['session']), ('alpha', a1, self.spawns[0]['sid'][:8]))
        self.assertTrue(ls['at'])
        self.assertEqual(st['next'], {'slug': 'beta', 'item': b1, 'title': 'b1'})
        self.assertIn('encendido', bus.starter_status_text(st))
        self.assertIn('hoy 1 de 3', bus.starter_status_text(st))
        self.assertIn('41 %', bus.starter_status_text(st))

    def test_status_blocked_by_and_defaults(self):
        os.remove(os.path.join(os.environ['AGENT_BUS_CONFIG_DIR'], 'starter.json'))
        st = bus.starter_status(self.c)
        self.assertEqual((st['on'], st['max_per_day'], st['weekly_stop_pct'], st['blocked_by']), (False, 5, 85, 'off'))
        self.assertIn('apagado', bus.starter_status_text(st))

    def test_cli_on_off_status_and_item_field(self):
        env = dict(os.environ, CLAUDE_SESSION_ID='', AGENT_BUS_STARTER_DRY='1')

        def run(*a):
            r = _real_run([sys.executable, str(PATH), *a], capture_output=True, text=True, env=env, timeout=20)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            return r.stdout
        a1 = self.add('alpha', 'a1')
        run('starter', 'off')
        self.assertFalse(json.loads(run('starter', 'status', '--json'))['on'])
        self.assertIn('off', run('starter', 'tick'))
        run('starter', 'on')
        self.assertTrue(json.loads(run('starter', 'status', '--json'))['on'])
        self.assertEqual(len(self.events('starter-switch')), 2)
        items = json.loads(run('initiative', 'items', 'alpha', '--json'))['items']
        self.assertIsNone(items[0]['starter'])
        self.tick()
        items = json.loads(run('initiative', 'items', 'alpha', '--json'))['items']
        self.assertEqual([x['starter'] for x in items if x['id'] == a1], ['started'])
        self.end(self.spawns[0]['sid'])
        self.set_on(True, max_per_day=1)
        self.tick()
        items = json.loads(run('initiative', 'items', 'alpha', '--json'))['items']
        self.assertEqual([x['starter'] for x in items if x['id'] == a1], ['noresult'])


class SettingsTest(Base):
    def cfg(self, **kw):
        with open(os.path.join(os.environ['AGENT_BUS_CONFIG_DIR'], 'starter.json'), 'w') as fh:
            fh.write(json.dumps(dict({'on': True}, **kw)))
        return bus.starter_settings()

    def test_max_per_day_bounds(self):
        for bad in (float('inf'), 1e9, -1, '5', True, 1000, 21, 3.0, None):
            self.assertEqual(self.cfg(max_per_day=bad)['max_per_day'], 5, bad)
        for good in (0, 1, 20):
            self.assertEqual(self.cfg(max_per_day=good)['max_per_day'], good)

    def test_weekly_stop_pct_bounds(self):
        for bad in (float('inf'), 1e9, -1, 0, 0.5, '80', True, 1000, 101, float('nan')):
            self.assertEqual(self.cfg(weekly_stop_pct=bad)['weekly_stop_pct'], 85, bad)
        for good in (1, 50.5, 100):
            self.assertEqual(self.cfg(weekly_stop_pct=good)['weekly_stop_pct'], good)

    def test_on_must_be_json_true(self):
        for bad in (1, 'true', 'yes', None):
            self.assertFalse(self.cfg(on=bad)['on'], bad)
        self.assertTrue(self.cfg(on=True)['on'])

    def test_resets_in_the_past_is_unknown(self):
        at = int(time.time()) - 60
        with open(os.environ['AGENT_BUS_USAGE_FILE'], 'w') as fh:
            json.dump({'live': {'name': 'x', 'at': at},
                       'accounts': {'x': {'seven_day': {'pct': 95, 'resets': int(time.time()) - 5, 'at': at}}}}, fh)
        self.assertIsNone(bus.starter_weekly_pct())


class LockTest(Base):
    def test_second_tick_while_one_runs_is_busy(self):
        import fcntl
        self.add('alpha', 'a1')
        fh = open(bus.starter_lock_path(), 'w')
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            r = self.tick()
        finally:
            fh.close()
        self.assertEqual(r, {'started': None, 'closed': [], 'blocked_by': 'busy'})
        self.assertEqual(self.spawns, [])
        self.assertEqual(self.tick()['started']['slug'], 'alpha')

    def test_busy_is_not_in_status(self):
        import fcntl
        fh = open(bus.starter_lock_path(), 'w')
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertNotEqual(bus.starter_status(self.c)['blocked_by'], 'busy')
        finally:
            fh.close()


class SpawnTest(Base):
    def setUp(self):
        super().setUp()
        self.cmds, self.rc = [], {}
        self.sleeps = []

        self.timeouts = []

        def fake_ssh(cmd, timeout=40):
            self.cmds.append(cmd)
            self.timeouts.append(timeout)
            for key, rc in self.rc.items():
                if key in cmd:
                    return rc, ''
            return 0, ''
        self.patches = [mock.patch.object(bus, 'ssh', fake_ssh),
                        mock.patch.object(bus, 'starter_sleep', lambda s: self.sleeps.append(s)),
                        mock.patch.dict(os.environ, {'AGENT_TASK_MODEL': ''})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        super().tearDown()

    def spawn(self, text='hello'):
        return self.saved_spawn(self.c, sid('d'), text, os.path.expanduser('~/work'))

    def test_ok_checks_binary_then_session(self):
        ok, name = self.spawn()
        self.assertTrue(ok, name)
        self.assertEqual(name, 'task-w' + 'd' * 8)
        self.assertIn('test -x', self.cmds[0])
        self.assertIn('new-session', self.cmds[1])
        self.assertIn('has-session -t =task-wdddddddd', self.cmds[2])
        self.assertEqual(self.sleeps, [bus.STARTER_SETTLE_S])

    def test_spawn_names_the_permission_mode_after_the_session_id(self):
        for model, flag in (('', ''), ('sonnet', '--model sonnet ')):
            with self.subTest(model=model), mock.patch.dict(os.environ, {'AGENT_TASK_MODEL': model}):
                self.cmds.clear()
                ok, name = self.spawn('do it')
                self.assertTrue(ok, name)
                inner = shlex.split([x for x in self.cmds if 'new-session' in x][0])[-1]
                self.assertTrue(inner.endswith(f"--session-id {sid('d')} --permission-mode auto {flag}'do it'"), inner)
                self.assertEqual(inner.count('--permission-mode auto'), 1)

    def test_spawn_worst_case_fits_in_the_tick_timeout(self):
        ok, name = self.spawn()
        self.assertTrue(ok, name)
        self.assertEqual(len(self.timeouts), 3)
        self.assertLessEqual(sum(self.timeouts) + sum(self.sleeps), 30)

    def test_claude_not_executable_is_a_failed_spawn_with_no_tmux(self):
        self.rc = {'test -x': 1}
        ok, why = self.spawn()
        self.assertFalse(ok)
        self.assertFalse(any('new-session' in x for x in self.cmds))

    def test_session_gone_after_settle_is_a_failed_spawn(self):
        self.rc = {'has-session': 1}
        ok, why = self.spawn()
        self.assertFalse(ok)

    def test_failed_check_goes_the_failed_spawn_path(self):
        bus.starter_spawn = self.saved_spawn
        self.rc = {'has-session': 1}
        a1 = self.add('alpha', 'a1')
        self.assertIsNone(self.tick()['started'])
        self.assertEqual(len(self.events('starter-fail')), 1)
        self.assertEqual(self.who(a1), 'free')

    def test_dry_run_command_quotes_a_hostile_title(self):
        title = "it's $(touch /tmp/x) and `id` here"
        with mock.patch.dict(os.environ, {'AGENT_BUS_STARTER_DRY': '1'}):
            ok, msg = self.spawn(title)
        self.assertFalse(ok)
        self.assertEqual(self.cmds, [])
        cmd = msg[len('dry run: '):]
        inner = shlex.split(cmd)[-1]
        self.assertEqual(shlex.split(inner)[-1], title)


class TierStartTest(Base):
    """The tier of the picked item reaches start_flag: routine starts on sonnet, everything else on opus."""
    def start(self, title, lane='small', tier='', env=None):
        """Run one tick with the real spawn in dry-run mode; return (the dry-run command, the model event)."""
        bus.starter_spawn = self.saved_spawn
        self.add('alpha', title, lane, tier)
        with mock.patch.dict(os.environ, {'AGENT_BUS_STARTER_DRY': '1'}), \
                mock.patch.object(bus, 'ssh', side_effect=AssertionError('ssh in dry run')):
            os.environ.pop('AGENT_TASK_MODEL', None)  # an empty value means «no flag»; patch.dict restores it
            os.environ.update(env or {})
            self.tick()
        fail = self.events('starter-fail')
        self.assertEqual(len(fail), 1)
        new = self.events('starter-start')[0]['session_id']
        return json.loads(fail[0]['data'])['why'], bus.model_event(self.c, new)

    def test_routine_starts_on_sonnet_and_records_it(self):
        cmd, model = self.start('look it up', tier='routine')
        self.assertIn('--model sonnet ', cmd)
        self.assertEqual(model, {'model': 'sonnet'})

    def test_no_tier_and_build_start_on_opus(self):
        for n, tier in enumerate(('', 'build')):
            self.tearDown(); self.setUp()
            cmd, model = self.start(f'work {n}', tier=tier)
            self.assertIn('--model opus ', cmd, tier)
            self.assertEqual(model, {'model': 'opus'}, tier)

    def test_effort_follows_the_tier(self):
        """build = high, routine = medium, no tier and a large routine item: no flag. lane start uses the same spawn."""
        for n, (tier, lane, want) in enumerate((('build', 'small', 'high'), ('build', 'large', 'high'),
                                                ('routine', 'small', 'medium'), ('', 'small', ''))):
            self.tearDown(); self.setUp()
            cmd, _ = self.start(f'work {n}', lane=lane, tier=tier)
            new = self.events('starter-start')[0]['session_id']
            self.assertEqual(bus.recorded_effort(self.c, new), want, tier)
            if want:
                self.assertIn(f' --effort {want} ', cmd)
            else:
                self.assertNotIn('--effort', cmd)

    def test_the_last_effort_of_a_lane_and_the_model(self):
        """An asked level stays. An observed one stays only on its model; else the default of the tier."""
        with mock.patch.dict(os.environ, {'AGENT_BUS_STARTER_DRY': '1'}):
            for n, (last, want) in enumerate((({'effort': 'max', 'asked': True, 'model': ''}, 'max'),
                                              ({'effort': 'max', 'asked': False, 'model': 'opus'}, 'max'),
                                              ({'effort': 'xhigh', 'asked': False, 'model': 'fable'}, 'high'),
                                              ({'effort': 'xhigh', 'asked': False, 'model': ''}, 'high'), ({}, 'high'))):
                msg = self.saved_spawn(self.c, f'L{n}', 'x', '', 'build', last)[1]
                self.assertIn(f'--model opus --effort {want} ', msg)
                self.assertEqual(bus.recorded_effort(self.c, f'L{n}'), want)

    def test_hard_marker_beats_routine(self):
        cmd, model = self.start('hard one [fable]', tier='routine')
        self.assertEqual(model['model'], 'fable')
        self.assertNotIn('--model sonnet', cmd)

    def test_env_override_wins(self):
        cmd, model = self.start('x', tier='routine', env={'AGENT_TASK_MODEL': 'opus'})
        self.assertIn('--model opus ', cmd)
        self.assertNotIn('--model sonnet', cmd)

    def test_tier_reaches_the_spawn_and_large_never_passes_routine(self):
        self.add('alpha', 'r', tier='routine')
        self.tick()
        self.assertEqual(self.spawns[-1]['tier'], 'routine')
        self.end(self.spawns[-1]['sid'])
        self.add('beta', 'plain')
        self.tick()
        self.assertIn(self.spawns[-1]['tier'], (None, ''))
        # a row that broke the rule in the table (an old edit): the starter still does not pass routine for large work
        self.end(self.spawns[-1]['sid'])
        i = self.add('beta', 'big', lane='large')
        with self.c:
            self.c.execute("UPDATE initiative_items SET tier='routine' WHERE id=?", (i,))
        with self.c:
            self.c.execute("UPDATE initiative_items SET state='done' WHERE title='plain'")
        self.tick()
        self.assertEqual(self.spawns[-1]['text'].count('large work'), 1)
        self.assertNotEqual(self.spawns[-1]['tier'], 'routine')

    def test_prompt_has_the_routine_line_for_routine_items_only(self):
        ini = {'slug': 'alpha', 'title': 'Alpha'}
        base = {'id': 1, 'title': 't', 'ref': '', 'lane': 'small'}
        self.assertIn('routine item', bus.starter_prompt(ini, dict(base, tier='routine')))
        self.assertNotIn('routine item', bus.starter_prompt(ini, dict(base, tier='build')))
        self.assertNotIn('routine item', bus.starter_prompt(ini, dict(base, tier='')))
        self.assertNotIn('routine item', bus.starter_prompt(ini, dict(base, tier='routine', lane='large')))


class RemoteTest(Base):
    """A host that is not the router host: on/off/status run on server through ssh(); the local file stays."""
    def setUp(self):
        super().setUp()
        self.cfg_path = os.path.join(os.environ['AGENT_BUS_CONFIG_DIR'], 'starter.json')
        os.remove(self.cfg_path)
        self.remote = mock.patch.dict(os.environ, {'AGENT_BUS_ROLE': 'client', 'AGENT_BUS_HOST': 'local',
                                                   'AGENT_BUS_ROUTER_HOST': 'server'})
        self.remote.start()
        self.cmds, self.answer = [], (0, 'Arranque automático: encendido\n', '')

        def fake_ssh(cmd, timeout=40, full=False):
            self.cmds.append(cmd)
            return self.answer if full else self.answer[:2]
        self.patches = [mock.patch.object(bus, 'ssh', fake_ssh),
                        mock.patch.object(bus, 'client_cli', side_effect=AssertionError('bus link')),
                        mock.patch.object(bus, 'cli', side_effect=AssertionError('local cli'))]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.remote.stop()
        super().tearDown()

    def main(self, *argv):
        out = io.StringIO()
        with mock.patch.object(sys, 'argv', ['agent-bus', *argv]), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                bus.main()
                code = 0
            except SystemExit as e:
                code = e.code
        self.err = err.getvalue()
        return code, out.getvalue()

    def test_on_off_status_run_on_mac_server(self):
        for sub in ('on', 'off', 'status'):
            code, out = self.main('starter', sub)
            self.assertEqual(code, 0)
            self.assertIn('encendido', out)
        self.assertEqual(len(self.cmds), 3)
        for sub, cmd in zip(('on', 'off', 'status'), self.cmds):
            self.assertEqual(shlex.split(cmd)[1:], ['starter', sub])
            self.assertTrue(cmd.startswith('"$HOME/.local/bin/agent-bus"'))
        self.assertFalse(os.path.exists(self.cfg_path))

    def test_json_and_session_flags_pass_through(self):
        self.main('starter', 'status', '--json')
        self.main('starter', 'on', '--session', "x'y")
        self.assertEqual(shlex.split(self.cmds[0])[1:], ['starter', 'status', '--json'])
        self.assertEqual(shlex.split(self.cmds[1])[1:], ['starter', 'on', '--session', "x'y"])

    def test_unreachable_mac_server_refuses_with_exit_1(self):
        for answer in ((255, '', 'ssh: connect to host server: Connection refused'), (None, '', 'timeout')):
            self.answer = answer
            for sub in ('on', 'off', 'status'):
                code, out = self.main('starter', sub)
                self.assertEqual(code, 1)
                self.assertIn('No pude llegar a server: el arranque automático no cambió.', self.err)
                self.assertEqual(out, '')
        self.assertFalse(os.path.exists(self.cfg_path))

    def test_remote_command_failure_passes_through(self):
        self.answer = (2, 'partial out\n', 'agent-bus: bad arguments\n')
        code, out = self.main('starter', 'status')
        self.assertEqual(code, 2)
        self.assertEqual(out, 'partial out\n')
        self.assertIn('agent-bus: bad arguments', self.err)
        self.assertNotIn('No pude llegar', self.err)

    def test_flags_before_the_subcommand_still_go_remote(self):
        code, _ = self.main('starter', '--json', 'status')
        self.assertEqual(code, 0)
        code, _ = self.main('starter', '--session', 'X', 'on')
        self.assertEqual(code, 0)
        self.assertEqual(shlex.split(self.cmds[0])[1:], ['starter', '--json', 'status'])
        self.assertEqual(shlex.split(self.cmds[1])[1:], ['starter', '--session', 'X', 'on'])
        self.assertFalse(os.path.exists(self.cfg_path))

    def test_tick_with_a_flag_first_exits_early(self):
        code, out = self.main('starter', '--json', 'tick')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['blocked_by'], 'host')
        self.assertEqual(self.cmds, [])

    def test_router_on_the_laptop_and_this_is_mac_server_refuses(self):
        with mock.patch.dict(os.environ, {'AGENT_BUS_ROLE': 'server', 'AGENT_BUS_ROUTER_HOST': 'local'}):
            code, _ = self.main('starter', 'on')
        self.assertEqual(code, 1)
        self.assertEqual(self.cmds, [])
        self.assertFalse(os.path.exists(self.cfg_path))

    def test_tick_on_a_host_that_is_not_the_router_exits_early(self):
        self.set_on(True)
        with mock.patch.object(bus, 'connect', side_effect=AssertionError('bus link')):
            code, out = self.main('starter', 'tick', '--json')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {'started': None, 'closed': [], 'blocked_by': 'host'})
        self.assertEqual(self.cmds, [])



class LocalCliNotRouterTest(Base):
    """cli itself (no main routing): on a host that is not the router host, on/off/status refuse and write nothing."""
    def setUp(self):
        super().setUp()
        self.cfg_path = os.path.join(os.environ['AGENT_BUS_CONFIG_DIR'], 'starter.json')
        os.remove(self.cfg_path)
        self.notrouter = mock.patch.dict(os.environ, {'AGENT_BUS_ROUTER_HOST': 'server', 'CLAUDE_SESSION_ID': ''})
        self.notrouter.start()

    def tearDown(self):
        self.notrouter.stop()
        super().tearDown()

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                bus.cli(list(argv))
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def test_on_off_refuse_and_write_nothing(self):
        for sub in ('on', 'off'):
            code, out, err = self.cli('starter', sub)
            self.assertEqual(code, 1)
            self.assertIn('el arranque automático no cambió', err)
        self.assertFalse(os.path.exists(self.cfg_path))
        self.assertEqual(self.events('starter-switch'), [])

    def test_status_does_not_show_local_values(self):
        for argv in (('starter', 'status'), ('starter', 'status', '--json'), ('starter',)):
            code, out, err = self.cli(*argv)
            self.assertEqual(code, 1)
            self.assertEqual(out, '')
            self.assertIn('server', err)


class OwnerWaitPushTest(Base):
    """An owner wait that no open Polar card asks is work for the starter after OWNER_NOCARD_H."""

    def owner_item(self, title='Owner decides', waits='Owner decides something', ref='', hours=3, slug='alpha'):
        iid = self.add(slug, title)
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime('%Y-%m-%dT%H:%M:%SZ')
        with self.c:
            self.c.execute("UPDATE initiative_items SET wait_kind='owner', waits_on=?, ref=?, wait_since=? WHERE id=?",
                           (waits, ref, since, iid))
        return iid

    def test_old_owner_wait_with_no_card_is_picked(self):
        iid = self.owner_item()
        ini, it = bus.starter_candidate(self.c, set())
        self.assertEqual(it['id'], iid)
        self.assertIn('no open Polar card asks him', bus.starter_prompt(ini, it))

    def test_open_card_in_ref_or_wait_keeps_it_waiting(self):
        self.owner_item(ref='polar:abcdef123456')
        self.owner_item(title='other', waits='Owner approves card 0123456789ab')
        self.assertIsNone(bus.starter_candidate(self.c, {'abcdef123456', '0123456789ab'}))

    def test_closed_card_is_picked(self):
        iid = self.owner_item(ref='polar:abcdef123456')
        self.assertEqual(bus.starter_candidate(self.c, {'999999999999'})[1]['id'], iid)

    def test_young_wait_and_unread_polar_are_left_alone(self):
        self.owner_item(hours=1)
        self.assertIsNone(bus.starter_candidate(self.c, set()))
        self.owner_item(title='old', hours=5)
        self.assertIsNone(bus.starter_candidate(self.c, None))

    def test_off_server_reads_no_polar(self):
        self.owner_item()
        self.assertIsNone(bus.starter_open_card_ids())
        self.assertIsNone(bus.starter_candidate(self.c))

    def test_free_item_still_comes_first_in_order(self):
        free = self.add('alpha', 'free one')
        self.owner_item()
        self.assertEqual(bus.starter_candidate(self.c, set())[1]['id'], free)


if __name__ == '__main__':
    unittest.main()
