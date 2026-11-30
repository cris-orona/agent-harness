"""A /clear gives the same Claude process a new session id: open waits and deliveries move to it (no second copy)."""
import os, sys
sys.path.insert(0, os.path.dirname(__file__))
import json, unittest
from test_agent_bus import BusBase, bus

OLD = 'f' * 8 + '-0000-0000-0000-' + '0' * 12
NEW = 'e' * 8 + '-0000-0000-0000-' + '0' * 12
OTHER = 'd' * 8 + '-0000-0000-0000-' + '0' * 12


class ClearMovesWaitsTest(BusBase):
    def server_start(self, sid, tmux='main-desk', source='startup'):
        bus.hook(json.dumps({'session_id': sid, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name,
                             'source': source}), host=bus.SERVER_LABEL, tmux=tmux, c=self.c)

    def park_with_wait(self, sid, key='abc123'):
        t = bus.now()
        with self.c:
            self.c.execute("INSERT INTO waits(session_id, kind, key, about, created_at) VALUES(?,?,?,?,?)",
                           (sid, 'polar', key, 'a card', t))
            self.c.execute("INSERT INTO deliveries(session_id, host, text, created_at) VALUES(?,?,?,?)",
                           (sid, bus.SERVER_LABEL, 'owner go', t))
            self.c.execute("UPDATE sessions SET parked_at=? WHERE session_id=?", (t, sid))

    def test_clear_in_same_tmux_moves_waits_and_deliveries(self):
        self.server_start(OLD)
        self.park_with_wait(OLD)
        bus.hook(json.dumps({'session_id': OLD, 'hook_event_name': 'SessionEnd', 'reason': 'clear'}),
                 host=bus.SERVER_LABEL, tmux='main-desk', c=self.c)
        self.server_start(NEW, source='clear')
        w = self.c.execute("SELECT session_id FROM waits").fetchall()
        d = self.c.execute("SELECT session_id FROM deliveries").fetchall()
        self.assertEqual({r[0] for r in w}, {NEW})
        self.assertEqual({r[0] for r in d}, {NEW})
        o = self.c.execute("SELECT ended_at, parked_at FROM sessions WHERE session_id=?", (OLD,)).fetchone()
        self.assertTrue(o['ended_at'])
        self.assertIsNone(o['parked_at'])
        ev = self.c.execute("SELECT data FROM events WHERE session_id=? AND type='cleared-into'", (OLD,)).fetchone()
        self.assertEqual(json.loads(ev[0])['to'], NEW)

    def test_clear_moves_open_followups_and_clears_waking(self):
        self.server_start(OLD)
        self.park_with_wait(OLD)
        t = bus.now()
        with self.c:
            self.c.execute("UPDATE waits SET waking_at=?", (t,))
            self.c.execute("INSERT INTO followups(session_id, kind, key, created_at) VALUES(?,?,?,?)", (OLD, 'pr', 'x#1', t))
            self.c.execute("INSERT INTO followups(session_id, kind, key, created_at, delivered_at) VALUES(?,?,?,?,?)",
                           (OLD, 'pr', 'x#2', t, t))
        self.server_start(NEW, source='clear')
        rows = {r['key']: r['session_id'] for r in self.c.execute("SELECT key, session_id FROM followups")}
        self.assertEqual(rows, {'x#1': NEW, 'x#2': OLD})
        self.assertIsNone(self.c.execute("SELECT waking_at FROM waits").fetchone()[0])

    def test_new_session_without_clear_moves_nothing(self):
        self.server_start(OLD)
        self.park_with_wait(OLD)
        self.server_start(NEW, source='startup')
        self.assertEqual({r[0] for r in self.c.execute("SELECT session_id FROM waits")}, {OLD})

    def test_clear_in_other_tmux_moves_nothing(self):
        self.server_start(OLD, tmux='task-wffffffff')
        self.park_with_wait(OLD)
        self.server_start(NEW, tmux='main-desk', source='clear')
        self.assertEqual({r[0] for r in self.c.execute("SELECT session_id FROM waits")}, {OLD})

    def test_woken_and_done_rows_stay(self):
        self.server_start(OLD)
        self.park_with_wait(OLD)
        with self.c:
            self.c.execute("UPDATE waits SET woken_at=?", (bus.now(),))
            self.c.execute("UPDATE deliveries SET done_at=?", (bus.now(),))
        self.server_start(NEW, source='clear')
        self.assertEqual({r[0] for r in self.c.execute("SELECT session_id FROM waits")}, {OLD})
        self.assertEqual({r[0] for r in self.c.execute("SELECT session_id FROM deliveries")}, {OLD})

    def test_laptop_clear_same_pane(self):
        self.hook({'session_id': OLD, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name})
        self.park_with_wait(OLD)
        self.hook({'session_id': NEW, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name, 'source': 'clear'})
        self.assertEqual({r[0] for r in self.c.execute("SELECT session_id FROM waits")}, {NEW})


if __name__ == '__main__':
    unittest.main()
