"""A delivery or a wake for a relieved session reaches the last successor and opens no other session (temp DB).

2026-12-25 00:33Z: delivery 12758 to 7fc0d99a had the ref of 12731, which had moved to the successor 6d493829. The unique
(session_id, ref) index refused the move, so the bus woke the relieved session: parked 3.2 h -> a fresh session, a
second leader next to the live one."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import json, unittest
from unittest import mock

from test_agent_bus import A, B, DeliverBase, bus, minutes_ago


def sid_of(n):
    return f'{n:08d}-0000-4000-8000-000000000000'


C, D = sid_of(1), sid_of(2)
REF = 'task:7d72aa8d727f'


class RelievedBase(DeliverBase):
    def setUp(self):
        super().setUp()
        self.panes = ['w4:p1', 'w4:p2', 'w4:p3', 'w4:p4']

    def handoff(self, old, new, pane='w4:p2'):
        code, msg = bus.handoff(self.c, old, 'x', 'n', new_sid=new, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)
        self.set_session(new, host='local', pane=pane)

    def child(self, parent, sid, at, **cols):
        """A session row that continues `parent`, started `at` minutes ago."""
        with self.c:
            bus.touch(self.c, sid)
        self.set_session(sid, handoff_from=parent, started_at=minutes_ago(at), **cols)

    def sids(self):
        return {r[0] for r in self.c.execute('SELECT session_id FROM sessions')}

    def parked(self, sid):
        return self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (sid,)).fetchone()[0]


class SameRefDeliveryTest(RelievedBase):
    def first_relief(self):
        """A -> C, and a delivery with REF to A that moved to C."""
        self.handoff(A, C)
        self.assertTrue(bus.deliver(self.c, A, 'first', ref=REF).startswith('delivered'))
        self.set_session(A, ended_at=minutes_ago(200))
        self.pane_calls.clear()

    def test_the_second_text_with_the_same_ref_goes_to_the_live_successor(self):
        self.first_relief()
        before = self.sids()
        out = bus.deliver(self.c, A, 'second', ref=REF)
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.pane_calls, [('w4:p2', 'second')])
        self.assertEqual(self.wake_calls, [])
        self.assertIsNone(self.parked(A))
        self.assertEqual(self.sids(), before)
        self.assertEqual({r['session_id'] for r in self.rows()}, {C})

    def test_two_handoffs_reach_the_last_one(self):
        self.first_relief()
        self.handoff(C, D, 'w4:p3')
        bus.deliver(self.c, A, 'at the tip', ref=REF)
        self.pane_calls.clear()
        for text in ('second', 'third'):
            out = bus.deliver(self.c, A, text, ref=REF)
            self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.pane_calls, [('w4:p3', 'second'), ('w4:p3', 'third')])
        self.assertEqual(self.wake_calls, [])

    def test_a_parked_successor_is_resumed(self):
        self.first_relief()
        self.handoff(C, D, 'w4:p3')
        bus.deliver(self.c, C, 'at the tip', ref=REF)
        self.set_session(D, parked_at=minutes_ago(30), ended_at=minutes_ago(30))
        out = bus.deliver(self.c, A, 'second', ref=REF)
        self.assertTrue(out.startswith('met '), out)
        self.assertEqual(self.wake_calls, [(1, D)])
        self.assertIsNone(self.parked(A))

    def test_the_same_text_again_is_a_duplicate(self):
        self.first_relief()
        out = bus.deliver(self.c, A, 'first', ref=REF)
        self.assertTrue(out.startswith('duplicate of'), out)
        self.assertEqual((self.pane_calls, self.wake_calls), ([], []))
        self.assertTrue(all(r['done_at'] for r in self.rows()))

    def test_a_moved_slack_row_still_finds_its_wait(self):
        ref = 'slack:C123:1700000000.000100'
        wid = self.add_wait(A, 'thread', 'C123:1.0', met=True, woken=True)
        with self.c:
            self.c.execute('UPDATE waits SET met_by=? WHERE id=?',
                           (json.dumps({'ts': '1700000000.000100', 'channel': 'C123'}), wid))
        self.assertEqual(bus.slack_wait_took(self.c, A, ref + '#77')['id'], wid)

    def test_no_successor_is_as_before(self):
        self.set_session(A, ended_at=minutes_ago(200), host='local')
        bus.deliver(self.c, A, 'resume me', ref=REF)
        self.assertEqual(self.wake_calls, [(1, A)])
        self.assertTrue(self.parked(A))


class SuccessorTest(RelievedBase):
    def test_a_chain_longer_than_ten(self):
        last = A
        for n in range(10, 40):
            self.child(last, sid_of(n), 100 - n)
            last = sid_of(n)
        self.assertEqual(bus.successor(self.c, A), last)
        self.assertEqual(bus.pin_successor(self.c, A), last)
        self.add_wait(A, 'ci', 'x')
        self.assertIn(last, bus.waiting_sids(self.c))

    def test_a_fork_goes_to_the_live_branch(self):
        self.child(A, C, 60, ended_at=minutes_ago(30))
        self.child(C, D, 30, pane='w4:p3')
        self.child(A, sid_of(3), 10, ended_at=minutes_ago(5))
        self.assertEqual(bus.successor(self.c, A), D)

    def test_two_live_branches_go_to_the_first_relief(self):
        # 7fc0d99a -> 6d493829 -> 23e3dbc8 (the leader) and, by the fault, 7fc0d99a -> 79fa2e34
        self.child(A, C, 60, ended_at=minutes_ago(30))
        self.child(C, D, 30, pane='w4:p3')
        self.child(A, sid_of(3), 10, pane='w4:p4')
        self.assertEqual(bus.successor(self.c, A), D)

    def fork_with_leader(self, **cols):
        """A was relieved by C (the leader), and later by the duplicate D, which is live."""
        self.set_session(A, ended_at=minutes_ago(200))
        self.child(A, C, 200, host='local', pane='w4:p2', **cols)
        self.child(A, D, 30, host='local', pane='w4:p3')

    def test_the_holder_of_the_lane_wins_while_it_is_parked(self):
        self.fork_with_leader(parked_at=minutes_ago(5))
        self.assertEqual(bus.successor(self.c, A), D)
        self.assertEqual(bus.lane_take(self.c, 'leader', C)[0], 0)
        self.assertEqual(bus.successor(self.c, A), C)

    def test_the_lane_wins_over_the_first_relief(self):
        self.fork_with_leader()
        self.assertEqual(bus.lane_take(self.c, 'leader', D)[0], 0)
        self.assertEqual(bus.successor(self.c, A), D)

    def test_a_closed_holder_of_the_lane_does_not_win(self):
        self.fork_with_leader()
        bus.lane_take(self.c, 'leader', C)
        self.set_session(C, ended_at=minutes_ago(1))
        self.assertEqual(bus.successor(self.c, A), D)

    def test_a_holder_whose_spawn_failed_does_not_win(self):
        self.fork_with_leader()
        bus.lane_take(self.c, 'leader', C)
        self.set_session(C, pane='', tmux='')
        self.assertEqual(bus.successor(self.c, A), D)

    def test_another_lane_does_not_win(self):
        self.fork_with_leader(parked_at=minutes_ago(5))
        with self.c:
            self.c.execute("INSERT INTO claims(session_id, kind, key, role, at) VALUES(?, 'lane', 'other-map', 'primary', ?)",
                           (C, minutes_ago(5)))
        self.assertEqual(bus.successor(self.c, A), D)

    def test_a_delivery_to_the_old_leader_resumes_the_parked_holder_and_opens_no_session(self):
        self.fork_with_leader(parked_at=minutes_ago(5))
        bus.lane_take(self.c, 'leader', C)
        before = self.sids()
        bus.deliver(self.c, A, 'result of a task', ref=REF)
        self.assertEqual({r['session_id'] for r in self.rows()}, {C})
        self.assertNotIn('w4:p3', [p for p, _ in self.pane_calls])
        self.assertEqual(self.sids(), before)

    def test_a_successor_that_never_got_a_place_loses(self):
        self.child(A, C, 60)  # its spawn failed: no pane, no tmux
        self.child(A, D, 10, pane='w4:p3')
        self.assertEqual(bus.successor(self.c, A), D)

    def test_all_branches_gone_gives_the_newest(self):
        self.child(A, C, 60, ended_at=minutes_ago(50))
        self.child(A, D, 10, ended_at=minutes_ago(5))
        self.assertEqual(bus.successor(self.c, A), D)

    def test_a_cycle_ends(self):
        self.child(A, C, 60)
        self.set_session(A, handoff_from=C)
        self.assertEqual(bus.successor(self.c, A), C)


class RelievedWakeTest(RelievedBase):
    """A park under a relieved id (286b7f55, 463ecf51, 240ab99f): its met wait goes to the successor."""
    def setUp(self):
        super().setUp()
        self.one = []
        bus.wake = self.saved['wake']  # the real one (DeliverBase puts it back)
        p = mock.patch.object(bus, 'wake_one', lambda c, sid, ws, **kw: self.one.append(sid) or (True, f'woke {sid}'))
        p.start()
        self.addCleanup(p.stop)

    def relieved(self):
        self.handoff(A, C)
        self.handoff(C, D, 'w4:p3')
        self.set_session(A, parked_at=minutes_ago(200), ended_at=minutes_ago(200))
        self.add_wait(A, 'ci', 'open-one')
        return self.add_wait(A, 'time', '2026-12-15T16:00:00+00:00', met=True)

    def test_the_live_successor_gets_the_text(self):
        wid = self.relieved()
        before = self.sids()
        bus.wake(self.c)
        self.assertEqual(self.one, [])
        self.assertEqual([p for p, _ in self.pane_calls], ['w4:p3'])
        self.assertIn(f'agent-bus note {A}', self.pane_calls[0][1])
        self.assertIn('ci:open-one', self.pane_calls[0][1])
        self.assertIsNone(self.parked(A))
        self.assertTrue(self.c.execute('SELECT woken_at FROM waits WHERE id=?', (wid,)).fetchone()[0])
        self.assertEqual(self.sids(), before)
        bus.wake(self.c)
        self.assertEqual(len(self.pane_calls), 1)

    def test_a_parked_successor_is_resumed(self):
        self.relieved()
        self.set_session(D, parked_at=minutes_ago(30), ended_at=minutes_ago(30))
        bus.wake(self.c)
        self.assertEqual(self.one, [D])
        self.assertEqual(self.pane_calls, [])

    def test_a_text_that_does_not_go_in_stays_queued(self):
        self.relieved()
        self.rc = 3  # the owner is typing
        bus.wake(self.c)
        r = self.rows()[0]
        self.assertEqual((r['session_id'], r['done_at']), (D, None))
        self.assertIsNone(self.parked(A))

    def test_a_wait_of_an_open_delivery_is_left_to_it(self):
        self.relieved()
        did, _ = bus.delivery_add(self.c, D, 'x', ref='r')
        with self.c:
            self.c.execute('UPDATE waits SET delivery_id=? WHERE met_at IS NOT NULL', (did,))
        bus.wake(self.c)
        self.assertEqual((self.one, self.pane_calls, len(self.rows())), ([], [], 1))

    def test_a_wait_met_meanwhile_keeps_the_park_and_goes_next(self):
        first = self.relieved()
        real, late = bus.wake_text, []

        def text(c, rows, **kw):  # a second wait is met after the list was read
            if not late:
                late.append(self.add_wait(A, 'pr', 'o/r#9', met=True))
            return real(c, rows, **kw)
        with mock.patch.object(bus, 'wake_text', text):
            bus.wake(self.c)
            self.assertTrue(self.parked(A))
            bus.wake(self.c)
        self.assertEqual(len(self.pane_calls), 2)
        self.assertIsNone(self.parked(A))
        self.assertEqual(self.c.execute('SELECT COUNT(*) FROM waits WHERE id IN (?,?) AND woken_at IS NOT NULL',
                                        (first, late[0])).fetchone()[0], 2)

    def test_a_cut_leaves_the_row_and_the_marks_together(self):
        wid = self.relieved()
        with mock.patch.object(bus, 'event', side_effect=RuntimeError('cut')):
            with self.assertRaises(RuntimeError):
                bus.wake(self.c)
        self.assertEqual(len(self.rows()), 0)
        self.assertIsNone(self.c.execute('SELECT woken_at FROM waits WHERE id=?', (wid,)).fetchone()[0])
        bus.wake(self.c)
        self.assertEqual(len(self.pane_calls), 1)

    def test_another_wake_has_the_lease(self):
        self.relieved()
        self.assertTrue(bus.take_wake_lease(self.c, A))
        self.assertTrue(bus.wake_successor(self.c, A, D).startswith('later'))
        self.assertEqual(len(self.rows()), 0)

    def test_a_handoff_that_never_started_resumes_the_old_session(self):
        self.child(A, C, 60, last_seen=minutes_ago(60))
        self.set_session(A, parked_at=minutes_ago(20), ended_at=minutes_ago(20))
        self.add_wait(A, 'ci', 'x', met=True)
        bus.wake(self.c)
        self.assertEqual(self.one, [A])

    def test_resumes_count_for_max_n(self):
        for n in range(4):
            old, new = sid_of(50 + n), sid_of(60 + n)
            with self.c:
                bus.touch(self.c, old)
            self.child(old, new, 60, parked_at=minutes_ago(30), ended_at=minutes_ago(30))
            self.set_session(old, parked_at=minutes_ago(200), ended_at=minutes_ago(200))
            self.add_wait(old, 'ci', f'x{n}', met=True)
        bus.wake(self.c, max_n=2)
        self.assertEqual(len(self.one), 2)

    def test_the_slack_message_of_a_relieved_wait_is_typed_once(self):
        self.relieved()
        with self.c:
            self.c.execute("UPDATE waits SET kind='thread', key='C1:1.0', met_by=? WHERE met_at IS NOT NULL",
                           (json.dumps({'ts': '1700000000.000100', 'channel': 'C1'}),))
        bus.deliver(self.c, A, 'the message', ref='slack:C1:1700000000.000100')
        bus.wake(self.c)
        self.assertEqual(self.pane_calls, [('w4:p3', 'the message')])

    def slack_wait(self, sid, kind, key):
        wid = self.add_wait(sid, kind, key, met=True)
        with self.c:
            self.c.execute('UPDATE waits SET met_by=? WHERE id=?',
                           (json.dumps({'ts': '1700000000.000100', 'channel': 'C1'}), wid))
        return wid

    def test_two_waits_met_by_one_message_are_typed_once(self):
        self.handoff(A, C)
        self.set_session(A, parked_at=minutes_ago(200), ended_at=minutes_ago(200))
        self.slack_wait(A, 'thread', 'C1:1.0')
        self.slack_wait(A, 'person', 'Someone')
        bus.deliver(self.c, A, 'the message', ref='slack:C1:1700000000.000100')
        bus.wake(self.c)
        self.assertEqual(self.pane_calls, [('w4:p2', 'the message')])

    def test_the_wait_of_a_parked_successor_covers_the_relieved_one(self):
        self.handoff(A, C)
        for sid in (A, C):
            self.set_session(sid, parked_at=minutes_ago(30), ended_at=minutes_ago(30))
            self.slack_wait(sid, 'thread', 'C1:1.0')
        bus.deliver(self.c, A, 'the message', ref='slack:C1:1700000000.000100')
        bus.wake(self.c)
        self.assertEqual((self.one, len(self.rows())), ([C], 1))

    def test_a_slack_message_does_not_use_up_the_wait_when_the_handoff_never_started(self):
        self.child(A, C, 60, last_seen=minutes_ago(60))
        self.set_session(A, parked_at=minutes_ago(20), ended_at=minutes_ago(20))
        self.slack_wait(A, 'thread', 'C1:1.0')
        bus.deliver(self.c, A, 'the message', ref='slack:C1:1700000000.000100')
        bus.wake(self.c)
        self.assertEqual(self.one, [A])

    def test_a_wait_left_to_its_delivery_does_not_count_for_max_n(self):
        for n in range(2):
            old, new = sid_of(50 + n), sid_of(60 + n)
            with self.c:
                bus.touch(self.c, old)
            self.child(old, new, 60, parked_at=minutes_ago(30), ended_at=minutes_ago(30))
            self.set_session(old, parked_at=minutes_ago(200), ended_at=minutes_ago(200))
            wid = self.add_wait(old, 'ci', f'x{n}', met=True)
            did, _ = bus.delivery_add(self.c, new, 'x', ref=f'r{n}')
            with self.c:
                self.c.execute('UPDATE waits SET delivery_id=?, met_at=? WHERE id=?', (did, minutes_ago(50), wid))
        self.set_session(B, parked_at=minutes_ago(20), ended_at=minutes_ago(20))
        self.add_wait(B, 'ci', 'ready', met=True)
        bus.wake(self.c, max_n=2)
        self.assertEqual(self.one, [B])

    def test_the_server_leaves_a_laptop_session_whose_handoff_never_started_to_the_laptop(self):
        self.child(A, C, 60, last_seen=minutes_ago(60))
        self.set_session(A, parked_at=minutes_ago(20), ended_at=minutes_ago(20), host='local')
        self.add_wait(A, 'ci', 'x', met=True)
        with mock.patch.object(bus, 'bus_role', lambda: 'server'), \
                mock.patch.object(bus, 'tell_laptop_wait', lambda *a: False):
            bus.wake(self.c)
        self.assertEqual(self.one, [])

    def test_no_successor_is_as_before(self):
        self.set_session(A, parked_at=minutes_ago(200), ended_at=minutes_ago(200))
        self.add_wait(A, 'ci', 'x', met=True)
        bus.wake(self.c)
        self.assertEqual(self.one, [A])


class ParkOwnIdTest(RelievedBase):
    """`park --session <old id>` from the successor parks the successor."""
    def test_the_caller_of_the_chain_is_parked(self):
        self.handoff(A, C)
        with mock.patch.object(bus, 'session_from_pids', lambda: C):
            self.assertEqual(bus.park_sid(self.c, A), C)

    def test_other_callers_keep_the_id(self):
        self.handoff(A, C)
        for me in (A, B, None):
            with mock.patch.object(bus, 'session_from_pids', lambda: me), \
                    mock.patch.dict(os.environ, {'CLAUDE_SESSION_ID': '', 'POLAR_SESSION_ID': ''}):
                self.assertEqual(bus.park_sid(self.c, A), A)
        with mock.patch.object(bus, 'session_from_pids', lambda: C):
            self.assertEqual(bus.park_sid(self.c, B), B)


if __name__ == '__main__':
    unittest.main()
