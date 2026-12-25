"""agent-bus lanes and the initiative state page; deliveries cancel."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402
import contextlib, io, json, sqlite3, subprocess, tempfile, threading, time, unittest
from pathlib import Path
from unittest import mock
from test_agent_bus_items import A, B, C, PATH, Base, bus

ART = 'f2f7b2c0-10c2-4baa-851a-6ce76e1162fc'
LANE = {'initiative': 'demo', 'what': 'the only session that uploads «Page»', 'artifacts': [ART], 'artifact_titles': ['Page'],
        'repo': 'owner/proto', 'send': 'node tools/change.js send', 'preupload': 'sh pre.sh'}


class LaneBase(Base):
    def setUp(self):
        super().setUp()
        t = self.tmp.name
        Path(t, 'lanes.json').write_text(json.dumps({'page': LANE}))
        p = mock.patch.dict(os.environ, AGENT_BUS_CONFIG_DIR=t, AGENT_BUS_CLIENT_DIR=t)
        p.start()
        self.addCleanup(p.stop)
        self.cache = Path(t, 'state-cache/demo.md')

    def holder(self):
        return bus.lane_holder(self.c, 'page')

    def sql(self, q, *a):
        with self.c:
            self.c.execute(q, a)

    def offline(self, *a):
        env = dict(os.environ, AGENT_BUS_ROLE='client', AGENT_BUS_REMOTE_CMD='/usr/bin/false', CLAUDE_SESSION_ID='')
        env.pop('AGENT_BUS_DB')
        return subprocess.run([sys.executable, str(PATH), *a], capture_output=True, text=True, env=env, timeout=30)


class LaneTest(LaneBase):
    def test_take_who_release_list(self):
        self.assertEqual(self.js('lane', 'who', 'page', '--json', code=3), {'lane': 'page', 'holder': None})
        self.cli('lane', 'take', 'page', '--session', A)
        since = self.holder()['since']
        self.cli('lane', 'take', 'page', '--session', A)  # already yours
        self.sql("UPDATE sessions SET title='The map' WHERE session_id=?", A)
        self.assertEqual(self.js('lane', 'who', 'page', '--json'),
                         {'lane': 'page', 'holder': A, 'title': 'The map', 'host': 'local', 'since': since})
        self.assertIn(A[:8], self.cli('lane', 'list').stdout)
        self.assertEqual(self.js('lane', 'list', '--json')[0]['holder']['session_id'], A)
        self.cli('lane', 'release', 'page', '--session', B, code=2)
        self.cli('lane', 'release', 'page', '--session', A)
        self.assertIsNone(self.holder())

    def test_refused_while_holder_is_live_or_parked(self):
        self.sql("UPDATE sessions SET title='The map' WHERE session_id=?", A)
        self.cli('lane', 'take', 'page', '--session', A)
        self.assertIn('«The map»', self.cli('lane', 'take', 'page', '--session', B, code=3).stderr)
        self.sql("UPDATE sessions SET parked_at=?, ended_at=? WHERE session_id=?", bus.now(), bus.now(), A)
        self.assertIn('(parked)', self.cli('lane', 'take', 'page', '--session', B, code=3).stderr)
        self.sql("UPDATE sessions SET parked_at=NULL WHERE session_id=?", A)  # ended, no successor
        self.cli('lane', 'take', 'page', '--session', B)
        self.assertEqual(self.holder()['session_id'], B)

    def test_force_needs_why_and_tells_the_old_holder(self):
        self.cli('lane', 'take', 'page', '--session', A)
        self.cli('lane', 'take', 'page', '--force', '--session', B, code=2)
        self.cli('lane', 'take', 'page', '--force', '--why', 'A is stuck', '--session', B)
        self.assertEqual(self.holder()['session_id'], B)
        rows = self.c.execute("SELECT session_id, text, sender_sid FROM deliveries").fetchall()
        self.assertEqual([(r[0], r[2]) for r in rows], [(A, B)])
        self.assertIn('A is stuck', rows[0]['text'])
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM events WHERE type='lane-forced'").fetchone()[0], 1)

    def test_unknown_lane_and_generic_claim_are_refused(self):
        self.assertIn('Known lanes: page', self.cli('lane', 'take', 'nope', '--session', A, code=2).stderr)
        self.assertIn('lane take', self.cli('claim', 'lane', 'page', '--session', A, code=2).stderr)

    def test_handoff_moves_the_lane(self):
        self.cli('lane', 'take', 'page', '--session', A)
        code, msg = bus.handoff(self.c, A, 'x', 'n', new_sid=C, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)
        self.assertEqual(self.holder()['session_id'], C)
        self.cli('lane', 'take', 'page', '--session', B, code=3)

    def test_clear_moves_the_lane_and_the_initiative(self):
        start = lambda s, src: bus.hook(json.dumps({'session_id': s, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name,  # noqa: E731
                                                    'source': src}), host='server', tmux='t1', c=self.c)
        start(C, 'startup')
        self.cli('lane', 'take', 'page', '--session', C)
        self.sql("INSERT INTO claims(kind, key, session_id, role, at) VALUES('initiative', 'demo', ?, 'primary', ?)", C, bus.now())
        new = 'e' * 8 + C[8:]
        start(new, 'clear')
        self.assertEqual(self.holder()['session_id'], new)
        self.assertEqual(bus.state_slugs(self.c, new), ['demo'])

    def start(self, s, src):
        bus.hook(json.dumps({'session_id': s, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name, 'source': src}),
                 host='server', tmux='t1', c=self.c)

    def test_compact_moves_no_lane(self):
        """A holds the lane and ends; B starts in the same tmux and compacts: B gets nothing."""
        for src in ('startup', 'compact'):
            self.start(C, 'startup')
            self.cli('lane', 'take', 'page', '--session', C)
            self.sql("INSERT INTO claims(kind, key, session_id, role, at) VALUES('initiative', 'demo', ?, 'primary', ?)", C, bus.now())
            self.sql('UPDATE sessions SET ended_at=? WHERE session_id=?', bus.now(), C)
            new = 'e' * 8 + C[8:]
            self.start(new, 'startup')
            self.start(new, src)
            self.assertIsNone(self.holder(), src)
            self.assertEqual(bus.state_slugs(self.c, new), [], src)
            self.sql('DELETE FROM claims')

    def test_short_session_id_is_stored_in_full(self):
        self.cli('lane', 'take', 'page', '--session', A[:8])
        self.assertEqual(self.c.execute("SELECT session_id FROM claims WHERE kind='lane'").fetchone()[0], A)
        self.cli('lane', 'release', 'page', '--session', A[:8])
        with self.c:
            bus.touch(self.c, A[:-1] + '7')
        for bad, text in ((A[:8], '2 live sessions'), (C, 'no live session'), (A[:4], 'no live session')):
            self.assertIn(text, self.cli('lane', 'take', 'page', '--session', bad, code=2).stderr)
        self.sql('UPDATE sessions SET ended_at=? WHERE session_id=?', bus.now(), A[:-1] + '7')
        self.cli('lane', 'take', 'page', '--session', A[:8])  # one of the two ended
        self.assertEqual(self.holder()['session_id'], A)

    def test_release_only_closes_the_callers_claim(self):
        self.cli('lane', 'take', 'page', '--session', A)
        q = "SELECT COUNT(*) FROM claims WHERE kind='lane' AND released_at IS NULL"
        self.sql("INSERT INTO claims(kind, key, session_id, role, at) VALUES('lane', 'page', ?, 'also', '2026-01-01T00:00:00Z')", B)
        self.assertEqual(bus.lane_release(self.c, 'page', B)[0], 2)
        self.assertEqual(self.c.execute(q).fetchone()[0], 2)
        self.assertEqual(bus.lane_release(self.c, 'page', A)[0], 0)
        self.assertEqual(self.holder()['session_id'], B)  # its claim was not touched

    def test_force_does_not_wake_a_parked_holder(self):
        self.cli('lane', 'take', 'page', '--session', A)
        with self.c:
            bus.event(self.c, A, 'park', {'note': 'my own note', 'waits': []})
        self.sql('UPDATE sessions SET parked_at=?, ended_at=? WHERE session_id=?', bus.now(), bus.now(), A)
        out = self.cli('lane', 'take', 'page', '--force', '--why', 'A sleeps', '--session', B).stdout
        self.assertIn('not awake', out)
        self.assertEqual(self.holder()['session_id'], B)
        for t in ('deliveries', 'waits'):  # nothing that resumes A
            self.assertEqual(self.c.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0], 0)
        note = self.cli('note', A).stdout
        self.assertLess(note.index('my own note'), note.index('A sleeps'))
        with self.c:
            bus.event(self.c, A, 'park', {'note': 'automatic', 'auto_note': True})
        self.assertIn('A sleeps', self.cli('note', A).stdout)  # a fresh wake wrote its automatic note after it
        with self.c:
            bus.event(self.c, A, 'park', {'note': 'later note', 'waits': []})
        self.assertEqual(self.cli('note', A).stdout, 'later note\n')

    def test_offline_is_exit_4(self):
        for a in (('who', 'page', '--json'), ('take', 'page', '--session', A), ('list',), ('start', 'page', '--json')):
            r = self.offline('lane', *a)
            self.assertEqual((r.returncode, r.stdout), (4, ''), a)


class StartTest(LaneBase):
    """`lane start`. The spawn is a stub and ssh() fails the test: no tmux, no claude."""
    START = {'prompt': 'Load the skill.', 'tier': 'build', 'pin': 'boss'}

    def setUp(self):
        super().setUp()
        Path(self.tmp.name, 'lanes.json').write_text(json.dumps({'page': dict(LANE, start=self.START), 'plain': LANE}))
        self.spawns, self.result, self.during = [], (True, 'tmux'), None

        self.efforts = []

        def spawn(c, new, text, cwd, tier=None, last=None):
            self.spawns.append((new, text, tier))
            self.efforts.append(last)
            if self.during:
                self.during()
            if isinstance(self.result, Exception):
                raise self.result
            return self.result
        for p in (mock.patch.object(bus, 'starter_spawn', spawn),
                  mock.patch.object(bus, 'ssh', side_effect=AssertionError('a real ssh or tmux'))):
            p.start()
            self.addCleanup(p.stop)

    def start(self, *a, code=0):
        out, self.err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(self.err), self.assertRaises(SystemExit) as e:
            bus.cli(['lane', 'start', *a])
        self.assertEqual(e.exception.code, code, self.err.getvalue())
        return out.getvalue()

    def pins(self):
        return [tuple(r) for r in self.c.execute('SELECT session_id, label FROM session_pins')]

    def test_a_live_or_parked_holder_is_the_answer(self):
        self.cli('lane', 'take', 'page', '--session', A)
        self.assertEqual(json.loads(self.start('page', '--json')), {'session': A, 'started': False})
        self.sql('UPDATE sessions SET parked_at=?, ended_at=? WHERE session_id=?', bus.now(), bus.now(), A)
        self.assertEqual(self.start('page'), A + '\n')
        self.assertEqual((self.spawns, self.pins()), ([], []))

    def test_nobody_starts_one_session(self):
        self.cli('lane', 'take', 'page', '--session', A)
        self.sql('UPDATE sessions SET ended_at=? WHERE session_id=?', bus.now(), A)  # its claim stays open
        d = json.loads(self.start('page', '--json'))
        new = d['session']
        self.assertEqual(d, {'session': new, 'started': True})
        self.assertEqual(self.spawns, [(new, 'Load the skill.', 'build')])
        row = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (new,)).fetchone()
        self.assertEqual((row['host'], row['tmux'], row['ended_at']), ('server', 'task-w' + new[:8], None))
        self.assertEqual(self.holder()['session_id'], new)
        self.assertEqual(self.pins(), [(new, 'boss')])
        self.cli('lane', 'take', 'page', '--session', new)  # the skill takes it again
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM claims WHERE kind='lane' AND released_at IS NULL").fetchone()[0], 1)

    def test_a_new_holder_keeps_the_effort_of_the_last_one(self):
        self.start('page')  # nobody before: the default of the tier
        first = self.spawns[-1][0]
        bus.record_effort(self.c, first, 'max')
        self.sql('UPDATE sessions SET ended_at=? WHERE session_id=?', bus.now(), first)
        self.start('page')
        self.assertEqual(self.efforts, [{}, {'effort': 'max', 'asked': True, 'model': ''}])

    def test_an_error_on_the_effort_does_not_stop_the_start(self):
        self.start('page')
        self.sql('UPDATE sessions SET ended_at=? WHERE session_id=?', bus.now(), self.spawns[-1][0])
        with mock.patch.object(bus, 'effort_event', side_effect=sqlite3.OperationalError('database is locked')):
            self.start('page')
        self.assertEqual((len(self.spawns), self.efforts[-1]), (2, {}))

    def test_two_calls_start_one_session(self):
        inside = []
        self.during = lambda: inside.append(json.loads(self.start('page', '--json')))  # a call while the first one spawns
        first = json.loads(self.start('page', '--json'))['session']
        self.assertEqual(json.loads(self.start('page', '--json')), {'session': first, 'started': False})
        self.assertEqual(inside, [{'session': first, 'started': False}])
        self.assertEqual(len(self.spawns), 1)

    def test_failed_spawn_frees_the_lane(self):
        self.kills()
        for self.result in ((False, 'tmux\nfailed'), OSError('no ssh')):
            self.assertEqual(self.start('page', '--json', code=1), '')
            self.assertEqual(self.err.getvalue().count('\n'), 1)
            new = self.spawns[-1][0]
            self.assertIsNone(self.holder())
            self.assertTrue(self.c.execute('SELECT ended_at FROM sessions WHERE session_id=?', (new,)).fetchone()[0])
            self.assertEqual(self.c.execute("SELECT COUNT(*) FROM claims WHERE released_at IS NULL").fetchone()[0], 0)
            self.assertEqual(self.c.execute("SELECT session_id FROM events WHERE type='lane-start-fail' ORDER BY rowid DESC").fetchone()[0], new)
        self.assertEqual(self.pins(), [])
        self.result = (True, 'tmux')
        self.assertTrue(json.loads(self.start('page', '--json'))['started'])

    def new(self):
        """The id of a session that `lane start` opened now. It did not register: the spawn is a stub."""
        return json.loads(self.start('page', '--json'))['session']

    def age(self, sid, seconds, seen=None):
        """`lane start` opened `sid` this long ago; `seen`: its last sign of life."""
        t = bus.ago_s(seconds)
        self.sql('UPDATE sessions SET started_at=?, last_seen=? WHERE session_id=?', t, seen or t, sid)
        self.sql("UPDATE events SET at=? WHERE session_id=? AND type='lane-start'", t, sid)

    def register(self, sid):
        self.sql("INSERT INTO events VALUES(?, ?, 'start', '{}')", bus.now(), sid)

    def tab_sync(self, sid):
        """What server-tasks sync_bus_tabs runs on the laptop for each live server row: it touches the row."""
        self.cli('register', '--session', sid, '--host', 'server', '--pane', 'w1:p1')
        self.assertGreater(self.row(sid)['last_seen'], self.row(sid)['started_at'])

    def row(self, sid):
        return self.c.execute('SELECT * FROM sessions WHERE session_id=?', (sid,)).fetchone()

    def open_claims(self, sid):
        return self.c.execute('SELECT COUNT(*) FROM claims WHERE session_id=? AND released_at IS NULL', (sid,)).fetchone()[0]

    def patch(self, name, fn):
        p = mock.patch.object(bus, name, fn)
        p.start()
        self.addCleanup(p.stop)

    def kills(self, error=None):
        out, self.ended_at_kill = [], []

        def kill(name, sid):
            out.append((name, sid))
            self.ended_at_kill.append(self.row(sid)['ended_at'])
            if error:
                raise error
            return True
        self.patch('starter_kill_tmux', kill)
        return out

    def no_tmux(self):
        """deliver() with no tmux to type into: the router inbox and the wakes are lists."""
        self.inbox, self.wakes, self.rc = [], [], 5
        self.patch('deliver_tmux', lambda name, text, stash=False: self.rc)
        self.patch('place_alive', lambda host, place: False)
        self.patch('append_inbox', self.inbox.append)
        self.patch('wake', lambda c, n=2, only=None, **kw: self.wakes.append(only) or [])
        self.patch('note_question_after_deliver', lambda *a: None)

    def assert_to_router(self, sid, out):
        self.assertTrue(out.startswith('router inbox'), out)
        self.assertIn('never started', out)
        self.assertEqual((len(self.inbox), self.wakes), (1, []))
        self.assertIn('the request', self.inbox[0])
        self.assertEqual(self.c.execute('SELECT COUNT(*) FROM waits').fetchone()[0], 0)
        self.assertTrue(self.row(sid)['ended_at'])
        self.assertIsNone(self.row(sid)['parked_at'])
        self.assertEqual(self.open_claims(sid), 0)
        self.assertIsNone(self.holder())
        did = self.c.execute('SELECT id FROM deliveries').fetchone()[0]
        self.assertIn('not needed', bus.redeliver(self.c, did)[1])  # the router does not send it again

    def test_message_during_the_spawn_waits_and_is_typed_later(self):
        self.no_tmux()
        out = []
        self.during = lambda: out.append(bus.deliver(self.c, self.spawns[-1][0], 'the request'))
        new = self.new()
        self.assertEqual(len(out), 1)
        self.assertIn('starts now', out[0])
        self.assertTrue(out[0].startswith('queued'), out)
        self.assertIsNone(self.row(new)['ended_at'])
        self.assertEqual((self.inbox, self.wakes), ([], []))
        self.rc = 0  # the session is up
        bus.pull(self.c)
        d = self.c.execute('SELECT * FROM deliveries').fetchone()
        self.assertTrue(d['done_at'])
        self.assertIn('delivered to ' + new[:8], d['outcome'])
        self.assertEqual((self.inbox, self.wakes), ([], []))

    def test_message_to_a_failed_start_goes_to_the_router(self):
        self.no_tmux()
        self.kills()
        self.result = (False, 'tmux failed')
        self.start('page', '--json', code=1)
        new = self.spawns[-1][0]
        self.assert_to_router(new, bus.deliver(self.c, new, 'the request'))

    def test_message_to_a_start_that_was_killed_goes_to_the_router(self):
        self.no_tmux()
        new = self.new()
        self.age(new, bus.LANE_SPAWN_S + 5)
        self.tab_sync(new)
        self.assert_to_router(new, bus.deliver(self.c, new, 'the request'))

    def test_message_to_a_registered_session_with_a_dead_tmux_resumes_it(self):
        self.no_tmux()
        new = self.new()
        self.register(new)
        out = bus.deliver(self.c, new, 'the request')
        self.assertIn('met task:deliver-', out)
        self.assertEqual((self.wakes, self.inbox), ([new], []))
        self.assertTrue(self.row(new)['ended_at'])

    def test_failed_spawn_kills_its_tmux(self):
        self.result = (False, 'timeout')
        for error in (None, OSError('no tmux')):
            kills = self.kills(error)
            self.start('page', '--json', code=1)
            new = self.spawns[-1][0]
            self.assertEqual(kills, [('task-w' + new[:8], new)])
            self.assertEqual(self.ended_at_kill, [None])  # the kill comes before the lane is free
            self.assertEqual('not killed (OSError: no tmux)' in self.err.getvalue(), bool(error))
            self.assertTrue(self.row(new)['ended_at'])
            self.assertEqual(self.open_claims(new), 0)
            self.assertIsNone(self.holder())

    def test_a_holder_that_never_registered_is_replaced(self):
        kills = self.kills()
        for parked in (None, bus.now()):
            kills.clear()
            old = self.new()
            self.sql("INSERT INTO claims(kind, key, session_id, role, at) VALUES('branch', 'r:b', ?, 'primary', ?)", old, bus.now())
            self.sql('UPDATE sessions SET parked_at=? WHERE session_id=?', parked, old)
            self.age(old, bus.STARTER_REGISTER_S + 60)
            self.assertEqual(self.js('lane', 'who', 'page', '--json', code=3), {'lane': 'page', 'holder': None})
            new = self.new()
            self.assertNotEqual(new, old)
            self.assertEqual(kills, [('task-w' + old[:8], old)])
            self.assertTrue(self.row(old)['ended_at'])
            self.assertIsNone(self.row(old)['parked_at'])
            self.assertEqual(self.open_claims(old), 0)
            self.assertEqual(self.holder()['session_id'], new)
            self.assertNotIn(old, dict(self.pins()))
            self.assertEqual(dict(self.pins())[new], 'boss')
            self.assertEqual(self.c.execute("SELECT COUNT(*) FROM events WHERE session_id=? AND type='lane-start-lost'",
                                            (old,)).fetchone()[0], 1)
            self.sql('UPDATE claims SET released_at=? WHERE released_at IS NULL', bus.now())  # the next round starts free

    def test_the_tab_sync_does_not_register_a_stuck_holder(self):
        kills = self.kills()
        old = self.new()
        self.age(old, bus.STARTER_REGISTER_S + 60)
        self.tab_sync(old)
        self.assertEqual(self.js('lane', 'who', 'page', '--json', code=3)['holder'], None)
        self.assertNotEqual(self.new(), old)
        self.assertEqual(kills, [('task-w' + old[:8], old)])

    def test_a_start_event_or_a_prompt_alone_registers_the_holder(self):
        def prompt(sid):
            self.sql('UPDATE sessions SET last_prompt_at=? WHERE session_id=?', bus.now(), sid)
        for mark in (self.register, prompt):
            new = self.new()
            self.age(new, bus.STARTER_REGISTER_S + 60)
            self.assertIsNone(self.holder())
            mark(new)
            self.assertEqual(self.holder()['session_id'], new)
            self.sql('UPDATE claims SET released_at=? WHERE released_at IS NULL', bus.now())  # the next round starts free

    def test_a_holder_that_lane_start_did_not_open_is_never_stuck(self):
        self.cli('lane', 'take', 'page', '--session', A)
        t = bus.ago_s(bus.STARTER_REGISTER_S + 60)
        self.sql('UPDATE sessions SET started_at=?, last_seen=? WHERE session_id=?', t, t, A)
        self.assertEqual(self.js('lane', 'who', 'page', '--json')['holder'], A)

    def test_lane_take_closes_a_stuck_holder(self):
        kills = self.kills()
        old = self.new()
        self.age(old, bus.STARTER_REGISTER_S + 60)
        code, _, tell = bus.lane_take(self.c, 'page', A)
        self.assertEqual((code, tell), (0, None))
        self.assertEqual(self.holder()['session_id'], A)
        self.assertEqual(kills, [('task-w' + old[:8], old)])
        self.assertTrue(self.row(old)['ended_at'])
        self.assertEqual((self.open_claims(old), self.pins()), (0, []))

    def test_a_young_holder_that_did_not_register_yet_keeps_the_lane(self):
        kills = self.kills()
        new = self.new()
        self.age(new, bus.STARTER_REGISTER_S - 60)
        self.assertEqual(self.js('lane', 'who', 'page', '--json')['holder'], new)
        self.assertEqual(json.loads(self.start('page', '--json')), {'session': new, 'started': False})
        self.assertEqual((len(self.spawns), kills), (1, []))

    def quiet_holder(self, live):
        new = self.new()
        self.register(new)
        self.age(new, (bus.LIVE_DAYS + 2) * 86400, seen=bus.ago(bus.LIVE_DAYS + 1))
        self.assertIsNone(self.holder())

        def tmux(name):
            self.assertEqual(name, 'task-w' + new[:8])
            self.sql('UPDATE sessions SET title=title')  # fails when lane_start holds the write lock during the tmux call
            return live
        self.patch('tmux_live', tmux)
        return new

    def test_a_quiet_holder_that_runs_keeps_the_lane(self):
        kills = self.kills()
        old = self.quiet_holder(True)
        self.assertEqual(json.loads(self.start('page', '--json')), {'session': old, 'started': False})
        self.assertTrue(bus.session_alive(self.row(old)))
        self.assertEqual(self.holder()['session_id'], old)
        self.assertEqual((len(self.spawns), kills), (1, []))

    def test_a_quiet_holder_with_a_dead_tmux_is_replaced(self):
        old = self.quiet_holder(False)
        d = json.loads(self.start('page', '--json'))
        self.assertTrue(d['started'])
        self.assertNotEqual(d['session'], old)
        self.assertEqual(self.holder()['session_id'], d['session'])

    def test_a_quiet_holder_that_tmux_does_not_answer_for_stops_the_start(self):
        old = self.quiet_holder(None)
        self.assertEqual(self.start('page', '--json', code=1), '')
        self.assertIn(f'cannot tell whether {old[:8]} still runs', self.err.getvalue())
        self.assertEqual((len(self.spawns), self.open_claims(old), self.row(old)['ended_at']), (1, 1, None))

    def test_a_second_connection_waits_for_the_write_lock_of_the_first(self):
        """Both see a free lane; the second one comes to the lock while the first one's transaction is open."""
        inside, near, got, event = threading.Event(), threading.Event(), [], bus.event
        self.c.execute('PRAGMA busy_timeout=10000')

        def slow_event(c, sid, typ, data=None):
            event(c, sid, typ, data)
            if typ == 'lane-start' and not inside.is_set():  # the first one, not committed yet
                inside.set()
                near.wait(10)
                time.sleep(0.2)  # the second one is at the lock now

        def quiet(c, name):  # the last step before the lock
            if inside.is_set():
                near.set()
            return '', False
        self.patch('event', slow_event)
        self.patch('lane_quiet', quiet)

        def first():
            c1 = bus.connect()
            try:
                got.append(bus.lane_start(c1, 'page', self.START))
            finally:
                c1.close()
        th = threading.Thread(target=first)
        th.start()
        try:
            self.assertTrue(inside.wait(10))
            second = bus.lane_start(self.c, 'page', self.START)
        finally:
            near.set()
            th.join(10)
        self.assertEqual(got, [(self.spawns[0][0], True, '')])
        self.assertEqual(second, (self.spawns[0][0], False, ''))
        self.assertEqual(len(self.spawns), 1)

    def test_no_start_or_no_lane_is_exit_2(self):
        self.start('plain', code=2)
        self.assertIn('no `start`', self.err.getvalue())
        err = io.StringIO()  # lane_cli itself: cli() as the laptop would open a real link to the server
        with mock.patch.object(bus, 'bus_role', return_value='client'), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as e:
            bus.lane_cli(self.c, ['start', 'page'], ['start', 'page'])
        self.assertEqual(e.exception.code, 2)
        self.assertIn('the server only', err.getvalue())
        self.start('nope', code=2)
        self.assertIn('Known lanes', self.err.getvalue())
        self.assertEqual(self.spawns, [])


class StateTest(LaneBase):
    def test_page_content(self):
        self.cli('lane', 'take', 'page', '--session', A)
        self.cli('initiative', 'join', 'demo', '--session', A)
        self.cli('initiative', 'join', 'demo', '--session', B)
        self.sql("UPDATE sessions SET parked_at=? WHERE session_id=?", bus.now(), B)
        self.sql("INSERT INTO waits(session_id, kind, key, about, created_at) VALUES(?, 'person', 'Ana', 'the logo', ?)", B, bus.now())
        self.add('pick a colour', '--waits', 'the owner', '--wait-kind', 'owner')
        self.cli('initiative', 'item', 'take', str(self.add('write it')), '--session', A)
        self.add('free one')
        self.sql("UPDATE initiative_items SET source='github' WHERE id=?", self.add('gh row'))
        for i in range(4):
            self.sql("INSERT INTO initiative_notes(slug, at, session_id, text) VALUES('demo', ?, ?, ?)", bus.now(), A, f'note{i} ' + 'x' * 400)
        f = Path(self.tmp.name, 'p.md')
        f.write_text(' ')
        self.cli('initiative', 'state', 'demo', '--set-file', str(f), code=2)  # empty
        f.write_text('project words')
        self.cli('initiative', 'state', 'demo', '--set-file', str(f), '--source', 'digest', '--session', A)
        t = self.cli('initiative', 'state', 'demo').stdout
        lines = t.splitlines()
        self.assertRegex(lines[0], r'^State of Demo \(demo\), .* UTC$')
        self.assertIn('Refresh: agent-bus initiative state demo', lines[1])
        for s in (f'- page: {A[:8]}', f'- {B[:8]} local', 'parked, waits on person:Ana (the logo)', 'waits on the owner:', 'pick a colour',
                  f'write it [{A[:8]}]', 'free one', '1 GitHub rows', 'note3', 'note1', 'From the project (digest, set', 'project words'):
            self.assertIn(s, t)
        self.assertNotIn('gh row', t)
        self.assertNotIn('note0', t)
        self.assertNotIn('older than 24 h', t)
        self.assertEqual(self.cache.read_text(), t)
        self.sql("UPDATE initiative_state SET set_at='2026-01-01T00:00:00Z'")
        self.assertIn('(older than 24 h, may be stale)', self.cli('initiative', 'state', 'demo').stdout)
        self.assertEqual(self.js('initiative', 'state', 'demo', '--json')['project']['text'], 'project words')

    def test_cap_shortens_notes_first_then_free_items(self):
        for i in range(3):
            self.sql("INSERT INTO initiative_notes(slug, at, session_id, text) VALUES('demo', ?, ?, ?)", bus.now(), A, f'note{i} ' + 'x' * 400)
        d = bus.state_data(self.c, 'demo')
        d['free'] = [{'id': i, 'title': 'free item ' + 'y' * 60} for i in range(30)]
        full = len(bus.state_text(d, 99999))
        t = bus.state_text(d, full - 100)
        self.assertLessEqual(len(t), full - 100)
        self.assertEqual(t.count('- free:'), 30)
        self.assertIn('note2', t)
        t = bus.state_text(d, 1500)
        self.assertLessEqual(len(t), 1500)
        self.assertNotIn('note2', t)
        self.assertRegex(t, r'- … \d+ more')
        d['project'] = {'text': 'z' * 8000, 'source': 's', 'set_at': bus.now(), 'set_by': A, 'stale': False}
        t = bus.state_text(d, 6000)
        self.assertLessEqual(len(t), 6000)
        self.assertGreater(t.count('z'), 4500)
        self.assertIn('--max-chars 16000', t)

    def test_set_file_limits(self):
        f = Path(self.tmp.name, 'p.md')
        f.write_text('x' * 8001)
        self.assertIn('8000', self.cli('initiative', 'state', 'demo', '--set-file', str(f), code=2).stderr)
        f.write_text('x' * 8000)
        self.cli('initiative', 'join', 'demo', '--session', A)
        self.cli('initiative', 'state', 'demo', '--set-file', str(f), '--session', A)
        self.cli('initiative', 'state', 'nope', '--set-file', str(f), code=2)
        self.cli('initiative', 'state', 'nope', code=2)
        self.assertEqual(len(self.cli('initiative', 'state', 'demo', '--max-chars', '1000').stdout.strip()), 1000)

    def test_set_file_needs_the_initiative_or_its_lane(self):
        f = Path(self.tmp.name, 'p.md')
        f.write_text('words')
        put = ('initiative', 'state', 'demo', '--set-file', str(f), '--session')
        self.assertIn('Not stored', self.cli(*put, B, code=2).stderr)
        self.assertIsNone(self.c.execute('SELECT 1 FROM initiative_state').fetchone())
        self.cli('lane', 'take', 'page', '--session', B)
        self.cli(*put, B)
        self.cli(*put, A, '--force', code=2)  # no reason
        self.cli(*put, A, '--force', '--why', 'the map moved')
        self.assertEqual(self.c.execute('SELECT forced_why FROM initiative_state').fetchone()[0], 'the map moved')
        self.assertIn('not of this initiative: the map moved', self.cli('initiative', 'state', 'demo').stdout)
        self.cli(*put, B)
        self.assertNotIn('the map moved', self.cli('initiative', 'state', 'demo').stdout)

    def test_no_control_characters_on_the_page(self):
        self.sql("INSERT INTO initiative_notes(slug, at, session_id, text) VALUES('demo', ?, ?, ?)", bus.now(), A, 'no\x1b[31mte\x00 x')
        self.sql("INSERT INTO initiative_state(slug, text, source, set_at, set_by) VALUES('demo', ?, ?, ?, ?)",
                 'one\n\ttwo\x1b]0;t\x07\r', 'so\x1burce', bus.now(), A)
        self.sql("UPDATE initiatives SET title='De\x1bmo'")
        for t in (self.cli('initiative', 'state', 'demo').stdout, self.cache.read_text(),
                  json.dumps(self.js('initiative', 'state', 'demo', '--json'), ensure_ascii=False)):
            self.assertEqual([ch for ch in t if ord(ch) < 32 and ch not in '\n\t'], [])
            self.assertNotIn('\\u00', t)
        self.assertIn('one\n\ttwo', self.cache.read_text())

    def test_cleared_reads_the_old_id_until_its_claims_move(self):
        self.cli('initiative', 'join', 'demo', '--session', A)
        self.sql("UPDATE sessions SET pane='p1' WHERE session_id=?", A)
        with mock.patch.dict(os.environ, HERDR_PANE_ID='p1', AGENT_BUS_ROLE='local'):
            self.assertIn('State of Demo', self.cli('initiative', 'state', '--session', C, '--cleared').stdout)
            self.assertEqual(self.cli('initiative', 'state', '--session', C).stdout, '')
        with mock.patch.dict(os.environ, HERDR_PANE_ID='p2', AGENT_BUS_ROLE='local'):
            self.assertEqual(self.cli('initiative', 'state', '--session', C, '--cleared').stdout, '')

    def test_reads_keep_the_initiatives_of_the_session(self):
        known = Path(self.tmp.name, 'state-cache', 'session-' + A)
        self.cli('initiative', 'join', 'demo', '--session', A)
        self.assertEqual(known.read_text(), 'demo\n')
        self.sql('UPDATE claims SET released_at=?', bus.now())
        self.cli('initiative', 'state', '--session', A)
        self.assertEqual(known.read_text(), '')

    def test_join_prints_the_page(self):
        out = self.cli('initiative', 'join', 'demo', '--session', A).stdout
        self.assertLess(out.index('ok'), out.index('State of Demo'))

    def test_session_read(self):
        self.assertEqual(self.cli('initiative', 'state', '--session', A).stdout, '')
        self.cli('initiative', 'join', 'demo', '--session', A)
        self.assertIn('State of Demo', self.cli('initiative', 'state', '--session', A).stdout)
        # A fresh wake: the new id has no claims until the start is confirmed.
        self.assertEqual(bus.state_slugs(self.c, C), [])
        with self.c:
            bus.event(self.c, A, 'fresh-pending', {'new': C})
        self.assertEqual(bus.state_slugs(self.c, C), ['demo'])

    def test_offline_prints_the_copy_or_exit_4(self):
        r = self.offline('initiative', 'state', 'demo')
        self.assertEqual((r.returncode, r.stdout, r.stderr.count('\n')), (4, '', 1))
        t = self.cli('initiative', 'state', 'demo').stdout
        r = self.offline('initiative', 'state', 'demo')
        first, rest = r.stdout.split('\n', 1)
        self.assertEqual(r.returncode, 0)
        self.assertRegex(first, r'^cached .* UTC, bus offline$')
        self.assertEqual(rest, t)
        self.assertEqual(self.offline('initiative', 'state', '../demo').returncode, 4)
        self.assertEqual(self.offline('initiative', 'state', '--session', A).returncode, 4)


class CancelTest(LaneBase):
    def queue(self, sender):
        with self.c:
            return bus.delivery_add(self.c, A, 'hello', None, None, 'agent', sender=sender)[0]

    def row(self, did):
        return self.c.execute('SELECT * FROM deliveries WHERE id=?', (did,)).fetchone()

    def test_sender_cancels_and_other_does_not(self):
        did = self.queue(B)
        self.cli('deliveries', 'cancel', str(did), '--session', A, code=3)
        self.assertIsNone(self.row(did)['done_at'])
        self.cli('deliveries', 'cancel', str(did), '--session', B)
        self.assertEqual(self.row(did)['outcome'], f'cancelled by its sender {B[:8]}')
        self.cli('deliveries', 'cancel', str(did), '--session', B, code=3)  # done already
        did = self.queue(None)
        self.cli('deliveries', 'cancel', str(did), '--force', '--session', A, code=2)
        self.cli('deliveries', 'cancel', str(did), '--force', '--why', 'old', '--session', A)
        self.assertIn('(forced): old', self.row(did)['outcome'])

    def test_not_while_it_is_typed(self):
        did = self.queue(B)
        self.sql('UPDATE deliveries SET lease_at=? WHERE id=?', bus.now(), did)
        self.cli('deliveries', 'cancel', str(did), '--session', B, code=3)

    def test_cancelled_message_does_not_resume_the_session(self):
        did, did2 = self.queue(B), self.queue(B)
        for key, d in ((f'deliver-{did}', did), ('card1', did2)):
            self.sql("INSERT INTO waits(session_id, kind, key, created_at, met_at, delivery_id) VALUES(?, ?, ?, ?, ?, ?)",
                     A, 'polar' if key == 'card1' else 'task', key, bus.now(), bus.now(), d)
            self.cli('deliveries', 'cancel', str(d), '--session', B)
        rows = {r['key']: r for r in self.c.execute('SELECT * FROM waits')}
        self.assertTrue(rows[f'deliver-{did}']['cancelled_at'])
        self.assertEqual((rows['card1']['met_at'], rows['card1']['cancelled_at']), (None, None))  # it waits again

    def deliver(self, wait='polar:000000000009'):
        """A message for A that the bus holds (nothing is resumed)."""
        with mock.patch.object(bus, 'wake', return_value=[]), mock.patch.object(bus, 'can_wake', return_value=False):
            bus.deliver(self.c, A, f'hello {time.time()}', wait=wait, sender=B)
        return self.c.execute('SELECT MAX(id) FROM deliveries').fetchone()[0]

    def state(self):
        s = self.c.execute('SELECT parked_at, ended_at FROM sessions WHERE session_id=?', (A,)).fetchone()
        return tuple(s), [tuple(w) for w in self.c.execute(
            'SELECT kind, key, met_at, delivery_id FROM waits WHERE cancelled_at IS NULL')]

    def test_cancel_undoes_what_the_message_made(self):
        old = '2026-12-01T00:00:00Z'
        for parked, has_wait in ((None, False), (None, True), (old, False), (old, True)):
            for wait in ('polar:000000000009', None):
                self.sql('DELETE FROM waits')
                self.sql('UPDATE sessions SET ended_at=?, parked_at=? WHERE session_id=?', old, parked, A)
                if has_wait:
                    self.sql("INSERT INTO waits(session_id, kind, key, created_at) VALUES(?, 'polar', '000000000009', ?)", A, old)
                before = self.state()
                did = self.deliver(wait)
                self.assertTrue(self.state()[0][0])
                self.assertTrue([w for w in self.state()[1] if w[3] == did and w[2]])
                self.cli('deliveries', 'cancel', str(did), '--session', B)
                self.assertEqual(self.state(), before, (parked, has_wait, wait))

    def test_cancel_keeps_the_park_that_another_message_needs(self):
        self.sql("UPDATE sessions SET ended_at='2026-12-01T00:00:00Z' WHERE session_id=?", A)
        first = self.deliver('polar:000000000009')
        with self.c:
            self.c.execute('UPDATE deliveries SET done_at=? WHERE id=?', (bus.now(), first))
        second = self.deliver('polar:000000000008')
        self.sql('UPDATE deliveries SET done_at=NULL WHERE id=?', first)
        self.cli('deliveries', 'cancel', str(first), '--session', B)
        self.assertTrue(self.state()[0][0])
        self.assertEqual([w[1] for w in self.state()[1]], ['000000000008'])
        self.cli('deliveries', 'cancel', str(second), '--session', B)
        self.assertEqual(self.state()[1], [])

    def test_deliver_records_the_sender(self):
        env = dict(os.environ, CLAUDE_SESSION_ID=B)
        subprocess.run([sys.executable, str(PATH), 'deliver', A, '--text', 'hi'], env=env, capture_output=True, timeout=30)
        self.assertEqual(self.c.execute('SELECT sender_sid FROM deliveries').fetchone()[0], B)


if __name__ == '__main__':
    unittest.main()
