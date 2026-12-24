"""agent-bus lanes and the initiative state page; deliveries cancel."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402
import json, subprocess, tempfile, time, unittest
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

    def test_offline_is_exit_4(self):
        for a in (('who', 'page', '--json'), ('take', 'page', '--session', A), ('list',)):
            r = self.offline('lane', *a)
            self.assertEqual((r.returncode, r.stdout), (4, ''), a)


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
        self.cli('initiative', 'state', 'demo', '--set-file', str(f))
        self.cli('initiative', 'state', 'nope', '--set-file', str(f), code=2)
        self.cli('initiative', 'state', 'nope', code=2)
        self.assertEqual(len(self.cli('initiative', 'state', 'demo', '--max-chars', '1000').stdout.strip()), 1000)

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

    def test_deliver_records_the_sender(self):
        env = dict(os.environ, CLAUDE_SESSION_ID=B)
        subprocess.run([sys.executable, str(PATH), 'deliver', A, '--text', 'hi'], env=env, capture_output=True, timeout=30)
        self.assertEqual(self.c.execute('SELECT sender_sid FROM deliveries').fetchone()[0], B)


if __name__ == '__main__':
    unittest.main()
