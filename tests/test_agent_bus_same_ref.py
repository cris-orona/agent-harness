"""One ref, several texts: a retry of a message goes in once, another text with the same ref goes in too (temp DB).

2026-12-24: two sessions answered with the same `--ref task:<id>`. The unique (session_id, ref) index kept the first
one, and the second sender read «duplicate of 12779: delivered to …» while its text was dropped."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import subprocess, threading, unittest


from test_agent_bus import A, B, BusBase, DeliverBase, FakeDeliverMixin, PATH, bus
from test_agent_bus_relieved import C, RelievedBase

REF = 'task:1cef5eb3'
OLD_INSERT = ("INSERT OR IGNORE INTO deliveries(session_id, host, text, ref, wait, source, created_at, place, "
              "live_only, channel, kind, sender_sid) VALUES(?,'local',?,?,NULL,NULL,?,NULL,0,NULL,'other',NULL)")


class SameRefTest(DeliverBase):
    def setUp(self):
        super().setUp()
        self.set_session(host='local', pane='w4:p1')

    def texts(self):
        return [t for _, t in self.pane_calls]

    def test_a_second_text_with_the_same_ref_is_delivered(self):
        bus.deliver(self.c, A, 'first answer', ref=REF)
        out = bus.deliver(self.c, A, 'second answer', ref=REF)
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.texts(), ['first answer', 'second answer'])
        first, second = self.rows()
        self.assertEqual((first['ref'], second['ref']), (REF, f"{REF}#{second['id']}"))
        self.assertIn(f"delivery {first['id']} has another text with this ref", out)  # the sender sees it

    def test_a_retry_of_any_of_the_texts_goes_in_once(self):
        for text in ('one', 'two', 'three', 'two', 'one\n', 'three'):
            out = bus.deliver(self.c, A, text, ref=REF)
        ids = [r['id'] for r in self.rows()]
        self.assertEqual(self.texts(), ['one', 'two', 'three'])
        self.assertTrue(out.startswith(f'duplicate of {ids[2]}: delivered'), out)

    def test_the_second_text_waits_in_the_queue_like_any_message(self):
        self.rc = 5
        outs = [bus.deliver(self.c, A, t, ref=REF) for t in ('one', 'two', 'two')]
        ids = [r['id'] for r in self.rows()]
        self.assertEqual(len(ids), 2)
        self.assertTrue(outs[1].startswith(f'queued {ids[1]}'), outs)
        self.assertTrue(outs[2].startswith(f'duplicate of {ids[1]}: '), outs)

    def test_a_ref_that_only_looks_like_a_suffix_is_another_ref(self):
        # `pr:repo#12` is a ref of its own, not the 12th text of `pr:repo`
        for ref in ('pr:repo#12', 'pr:repo'):
            self.assertTrue(bus.deliver(self.c, A, 'same words', ref=ref).startswith('delivered'))
        self.assertEqual([r['ref'] for r in self.rows()], ['pr:repo#12', 'pr:repo'])

    def test_once_keeps_one_message_for_a_ref_and_says_so(self):
        bus.deliver(self.c, A, 'due today', ref='followup:7', once=True)
        out = bus.deliver(self.c, A, 'due yesterday', ref='followup:7', once=True)
        did = self.rows()[0]['id']
        self.assertEqual(self.texts(), ['due today'])
        self.assertTrue(out.startswith(f'duplicate of {did}: delivered'), out)
        self.assertIn('this other text was NOT sent', out)
        again = bus.deliver(self.c, A, 'due today', ref='followup:7', once=True)
        self.assertNotIn('NOT sent', again)

    def test_the_senders_of_the_bus_with_a_changing_text_send_once(self):
        ids = {bus.delivery_add(self.c, A, t, ref='followup:9', once=True) for t in ('x', 'x It was due on Monday')}
        self.assertEqual(len({i for i, _ in ids}), 1)
        with self.c:
            self.c.execute("INSERT INTO claims(session_id, kind, key, role, at) VALUES(?, 'lane', 'leader', "
                           "'primary', ?)", (A, bus.now()))
        one, two = [bus.leader_notice(self.c, {B}, 'stuck:abc:1', f'parada, {n} mensaje(s)') for n in (0, 1)]
        self.assertTrue(one)
        self.assertEqual(one, two)

    def test_two_senders_at_the_same_time(self):
        # one connection each: the write lock of the first INSERT covers the look for the text
        out, gate = [], threading.Barrier(6)

        def send(text):
            c = bus.connect()
            c.execute('PRAGMA busy_timeout=10000')
            gate.wait()
            out.append(bus.delivery_add(c, A, text, ref=REF))
            c.close()
        ts = [threading.Thread(target=send, args=(t,)) for t in ('a', 'b', 'a', 'b', 'a', 'b')]
        [t.start() for t in ts], [t.join() for t in ts]
        self.assertEqual(sorted(r['text'] for r in self.rows()), ['a', 'b'])
        self.assertEqual(sum(new for _, new in out), 2)

    def test_rows_of_the_old_and_the_new_bus_together(self):
        """Each machine is updated on its own; both write to the one database."""
        with self.c:
            self.c.execute(OLD_INSERT, (A, 'old one', REF, bus.now()))  # queued by the old bus
        self.assertFalse(bus.delivery_add(self.c, A, 'old one', ref=REF)[1])
        did, new = bus.delivery_add(self.c, A, 'new two', ref=REF)
        self.assertTrue(new)
        with self.c:
            n = self.c.execute(OLD_INSERT, (A, 'old one', REF, bus.now())).rowcount  # a retry of the old bus
        self.assertEqual(n, 0)
        # the old bus takes `#<row id>` off a ref (slack_waits), so it reads the second row too
        self.assertEqual(self.row(did)['ref'], f'{REF}#{did}')
        self.assertEqual(len([r for r in self.rows() if not r['done_at']]), 2)

    def test_an_empty_ref_is_no_ref(self):
        self.assertEqual([bus.delivery_add(self.c, A, 'x', ref='')[1] for _ in range(2)], [True, True])

    def test_redeliver_is_still_once(self):
        with self.c:
            did = self.c.execute("INSERT INTO deliveries(session_id, host, text, created_at, done_at, outcome) "
                                 "VALUES(?, 'local', 'lost', ?, ?, 'router inbox: no place')",
                                 (A, bus.now(), bus.now())).lastrowid
        self.assertTrue(bus.redeliver(self.c, did)[1].startswith('delivered'))
        self.assertTrue(bus.redeliver(self.c, did)[1].startswith('duplicate of'))
        self.assertEqual(len(self.pane_calls), 1)

    def test_a_clear_moves_a_queued_row_whose_ref_the_new_id_has(self):
        for sid, text in ((A, 'for the old id'), (B, 'for the new id')):
            bus.delivery_add(self.c, sid, text, ref=REF)
        with self.c:
            bus.deliveries_move(self.c, A, B)
        self.assertEqual([(r['session_id'], r['text']) for r in self.rows()],
                         [(B, 'for the old id'), (B, 'for the new id')])
        self.assertEqual(len({r['ref'] for r in self.rows()}), 2)

    def test_a_clear_closes_a_row_that_the_new_id_has_with_the_same_text(self):
        for sid in (A, B):
            bus.delivery_add(self.c, sid, 'same words', ref=REF)
        with self.c:
            bus.deliveries_move(self.c, A, B)
        first, second = self.rows()
        self.assertEqual((first['outcome'].split(':')[0], second['done_at']), (f"duplicate of {second['id']}", None))

    def test_a_slack_wait_sees_through_the_suffix(self):
        for text in ('one', 'two'):
            did, _ = bus.delivery_add(self.c, A, text, ref='slack:C1:5.0')
        w = self.add_wait(A, 'thread', 'C1:4.0', met=True)
        with self.c:
            self.c.execute('UPDATE waits SET met_by=? WHERE id=?', ('{"channel": "C1", "ts": "5.0"}', w))
        self.assertEqual([x['id'] for x in bus.slack_waits(self.c, A, self.row(did)['ref'])], [w])


class SameRefHandoffTest(RelievedBase):
    def test_a_retry_after_the_handoff_goes_in_once_for_each_text(self):
        self.rc = 5
        self.set_session(A, host='local', pane='w4:p1')
        for t in ('one', 'two'):
            bus.deliver(self.c, A, t, ref=REF)  # both wait
        self.handoff(A, C)
        self.rc = 0
        self.pane_calls.clear()
        for sid in (C, A):  # the senders try again, with the new id and with the old one
            for t in ('two', 'one'):
                bus.deliver(self.c, sid, t, ref=REF)
        while any(bus.pull(self.c)):
            pass
        self.assertEqual(sorted(t for _, t in self.pane_calls), ['one', 'two'])
        self.assertEqual({p for p, _ in self.pane_calls}, {'w4:p2'})
        self.assertEqual(self.wake_calls, [])

    def test_once_sees_the_row_that_moved_to_the_successor(self):
        self.set_session(A, host='local', pane='w4:p1')
        self.handoff(A, C)
        bus.deliver(self.c, A, 'relay', ref='slack:C1:1.0', once=True)
        out = bus.deliver(self.c, A, 'relay in other words', ref='slack:C1:1.0', once=True)
        self.assertTrue(out.startswith('duplicate of'), out)
        self.assertEqual([t for _, t in self.pane_calls], ['relay'])


class SameRefCliTest(BusBase, FakeDeliverMixin):
    """The command line, with a fake herdr-deliver."""
    def run_cli(self, *a):
        env = dict(os.environ, AGENT_BUS_ROLE='local', HERDR_BIN='/usr/bin/false', AGENT_BUS_NO_MOVE='1',
                   AGENT_BUS_CLIENT_DIR=os.path.join(self.tmp.name, 'client'), AGENT_BUS_SERVER_HOST='nohost.invalid',
                   HERDR_DELIVER_BIN=self.script, AGENT_BUS_INBOX=os.path.join(self.tmp.name, 'inbox.md'))
        return subprocess.run([sys.executable, str(PATH), *a], capture_output=True, text=True, env=env, timeout=30)

    def test_the_sender_reads_what_happened(self):
        self.script = self.make_fake(self.tmp.name)
        S = 'e' * 8 + '-0000-0000-0000-' + '0' * 12
        self.run_cli('register', '--session', S, '--pane', 'w4:p1')
        send = lambda text, *a: self.run_cli('deliver', S, '--text', text, '--ref', REF, *a)
        first, other, retry, once = send('one'), send('two'), send('two'), send('three', '--once')
        self.assertEqual([r.returncode for r in (first, other, retry, once)], [0, 0, 0, 0])
        self.assertTrue(other.stdout.startswith('delivered'), other.stdout)
        self.assertIn('another text with this ref', other.stdout)
        self.assertTrue(retry.stdout.startswith('duplicate of'), retry.stdout)
        self.assertIn('NOT sent', once.stdout)
        self.assertEqual(len(self.fake_calls()), 2)


if __name__ == '__main__':
    unittest.main()
