"""A live-only message that found its session closed goes to the handoff successor."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import json, unittest
from test_agent_bus import BusBase, bus, A, B, NEW


class MissedMoveTest(BusBase):
    def miss(self, sender=B, minutes=2, why='closed', ref=None, source=None):
        did, _ = bus.delivery_add(self.c, A, 'cross text', ref=ref, live_only=True, sender=sender, source=source)
        with self.c:
            self.c.execute('UPDATE deliveries SET done_at=?, outcome=? WHERE id=?',
                           (bus.ago_s(minutes * 60), f'not delivered: {A[:8]} is {why} (--if-live: no resume)', did))
        return did

    def handoff(self):
        code, msg = bus.handoff(self.c, A, 'x', 'note', new_sid=NEW, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)
        return self.got()

    def got(self):
        return [dict(r) for r in self.c.execute('SELECT * FROM deliveries WHERE session_id=? ORDER BY id', (NEW,))]

    def test_the_successor_gets_the_message_once(self):
        ids = [self.miss(why='closed', ref='r1'), self.miss(why='parked', ref='r2')]
        rows = self.handoff()
        self.assertEqual([r['ref'] for r in rows], [f'missed:{i}' for i in ids])
        self.assertEqual((rows[0]['live_only'], rows[0]['sender_sid'], rows[0]['done_at']), (1, B, None))
        self.assertIn(A[:8], rows[0]['text'].splitlines()[0])
        self.assertTrue(rows[0]['text'].endswith('\ncross text'))
        with self.c:
            self.assertEqual(bus.missed_move(self.c, A, NEW), 0)

    def test_old_or_automatic_messages_stay(self):
        self.miss(minutes=45, ref='r1')
        self.miss(sender=None, ref='r2')
        self.miss(source='lane', ref='r3')
        self.assertEqual(self.handoff(), [])

    def test_a_fresh_start_of_a_parked_session_and_its_retry(self):
        did = self.miss()
        with self.c:
            self.c.execute('UPDATE sessions SET parked_at=? WHERE session_id=?', (bus.now(), A))
            bus.touch(self.c, NEW)
            bus.event(self.c, A, 'fresh-pending', {'new': NEW})
        for _ in range(2):
            bus.fresh_finish(self.c, A, NEW, [], 7200, 'found running')
        self.assertEqual([r['ref'] for r in self.got()], [f'missed:{did}'])

    def test_a_clear_in_the_same_pane(self):
        did = self.miss()
        with self.c:
            self.c.execute("UPDATE sessions SET pane='w1:p9', last_seen=? WHERE session_id=?", (bus.now(), A))
        bus.hook(json.dumps({'session_id': NEW, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name, 'source': 'clear'}),
                 pre={'pane': 'w1:p9', 'cwd': self.tmp.name, 'branch': '', 'repo': '', 'title': ''}, c=self.c)
        self.assertEqual([r['ref'] for r in self.got()], [f'missed:{did}'])


if __name__ == '__main__':
    unittest.main()
