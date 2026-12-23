"""agent-bus lineage, initiative deliver (C2, C4) and the stuck input box (H1)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402
import importlib.machinery, importlib.util, json, subprocess, tempfile, unittest
from pathlib import Path
from unittest import mock

PATH = Path(__file__).resolve().parents[1] / 'bin/agent-bus'
loader = importlib.machinery.SourceFileLoader('agent_bus_rel', str(PATH))
spec = importlib.util.spec_from_loader('agent_bus_rel', loader)
bus = importlib.util.module_from_spec(spec)
loader.exec_module(bus)

def sid(ch):
    return ch * 8 + '-0000-0000-0000-' + '0' * 12
A, B, C, D = sid('a'), sid('b'), sid('c'), sid('d')


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ['AGENT_BUS_DB'] = os.path.join(self.tmp.name, 'bus.db')
        os.environ['AGENT_BUS_STATE_DIR'] = self.tmp.name
        self.c = bus.connect()

    def tearDown(self):
        self.c.close()
        self.tmp.cleanup()

    def session(self, s, **kw):
        with self.c:
            bus.touch(self.c, s)
            for k, v in kw.items():
                self.c.execute(f'UPDATE sessions SET {k}=? WHERE session_id=?', (v, s))


class LineageTest(Base):
    def test_chain_oldest_first_and_unknown(self):
        self.session(A)
        self.session(B, handoff_from=A, started_at='2026-11-25T01:00:00Z')
        self.session(C, handoff_from=B, started_at='2026-11-25T02:00:00Z')
        self.session(D)
        self.assertEqual(bus.lineage(self.c, A), [A, B, C])
        self.assertEqual(bus.lineage(self.c, C), [C])
        self.assertEqual(bus.lineage(self.c, 'zzz'), ['zzz'])

    def test_successors_sorted_by_start_with_cycle(self):
        self.session(A)
        self.session(C, handoff_from=A, started_at='2026-11-25T05:00:00Z')
        self.session(B, handoff_from=A, started_at='2026-11-25T01:00:00Z')
        self.session(D, handoff_from=B, started_at='2026-11-25T03:00:00Z')
        self.assertEqual(bus.lineage(self.c, A), [A, B, D, C])
        with self.c:
            self.c.execute("UPDATE sessions SET handoff_from=? WHERE session_id=?", (D, A))
        self.assertEqual(bus.lineage(self.c, A), [A, B, D, C])

    def test_cli(self):
        self.session(A)
        self.session(B, handoff_from=A)
        r = subprocess.run([sys.executable, str(PATH), 'lineage', A], capture_output=True, text=True,
                           env=dict(os.environ))
        self.assertEqual(json.loads(r.stdout), [A, B])


class InitiativeDeliverTest(Base):
    def setUp(self):
        super().setUp()
        self.got = []
        self.orig = bus.deliver
        bus.deliver = lambda c, s, text, **kw: self.got.append((s, text)) or 'ok'
        bus.initiative_set(self.c, 'plan-x', title='Plan X')

    def tearDown(self):
        bus.deliver = self.orig
        super().tearDown()

    def join(self, s):
        bus.initiative_set(self.c, 'plan-x', s, join=True)

    def test_bad_slug(self):
        self.assertEqual(bus.initiative_deliver(self.c, 'nope', 'hi')[0], 2)

    def test_none(self):
        code, res = bus.initiative_deliver(self.c, 'plan-x', 'hi')
        self.assertEqual((code, res['route'], res['session']), (3, 'none', None))
        self.assertEqual(self.got, [])

    def test_live_newest_wins_over_parked(self):
        self.session(A)
        self.join(A)
        self.session(B)
        self.join(B)
        with self.c:
            self.c.execute("UPDATE sessions SET last_seen=? WHERE session_id=?", (bus.ago_s(3600), A))
            self.c.execute("UPDATE sessions SET parked_at=?, ended_at=? WHERE session_id=?", (bus.now(), bus.now(), B))
        code, res = bus.initiative_deliver(self.c, 'plan-x', 'hi')
        self.assertEqual((code, res['route'], res['session']), (0, 'live', A))
        self.assertEqual(self.got, [(A, 'hi')])

    def test_parked_when_no_live(self):
        self.session(A)
        self.join(A)
        with self.c:
            self.c.execute("UPDATE sessions SET parked_at=?, ended_at=? WHERE session_id=?", (bus.now(), bus.now(), A))
        code, res = bus.initiative_deliver(self.c, 'plan-x', 'hi')
        self.assertEqual((code, res['route'], res['session']), (0, 'parked', A))

    def test_a_session_unseen_for_six_hours_is_not_live(self):
        self.session(A)
        self.join(A)
        with self.c:
            self.c.execute("UPDATE sessions SET last_seen=? WHERE session_id=?", (bus.ago_s(7 * 3600), A))
        self.assertEqual(bus.initiative_deliver(self.c, 'plan-x', 'hi')[1]['route'], 'none')
        self.session(B)
        self.join(B)
        with self.c:
            self.c.execute("UPDATE sessions SET parked_at=?, ended_at=? WHERE session_id=?", (bus.now(), bus.now(), B))
        res = bus.initiative_deliver(self.c, 'plan-x', 'hi')[1]
        self.assertEqual((res['route'], res['session']), ('parked', B))

    def test_missing_text_file_is_a_clean_error(self):
        self.c.close()
        p = subprocess.run([sys.executable, str(PATH), 'initiative', 'deliver', '--text-file', '/nonexistent/x.txt',
                            'plan-x'], capture_output=True, text=True, env=dict(os.environ), timeout=30)
        self.c = bus.connect()
        self.assertEqual(p.returncode, 1)
        self.assertNotIn('Traceback', p.stderr)
        self.assertIn('cannot read', p.stderr)

    def test_cli_arg_order_of_a_web_app(self):
        """A web app runs `initiative deliver --text-file - --source mando -- <slug>`: the --source value is no slug."""
        self.c.close()
        env = dict(os.environ)
        p = subprocess.run([sys.executable, str(PATH), 'initiative', 'deliver', '--text-file', '-', '--source', 'webapp',
                            '--', 'plan-x'], input='hi', capture_output=True, text=True, env=env, timeout=30)
        self.c = bus.connect()
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertEqual(json.loads(p.stdout)['route'], 'none')



BOX = '─' * 30
DRAFT = f"some output\n{BOX}\n❯ half a sentence typed\n{BOX}\n  ? for shortcuts\n"
PERMISSION = "Bash command\n  rm -rf build\nDo you want to proceed?\n❯ 1. Yes\n  2. No\nEsc to cancel\n"
WORKING = "Thinking…\n✻ Working (12s · esc to interrupt)\n"


class StuckBoxTest(Base):
    def setUp(self):
        super().setUp()
        self.saved = {k: getattr(bus, k) for k in ('place_screen', 'stuck_send_card', 'polar_card_choice',
                                                    'handoff_spawn_remote', 'ssh')}
        bus.ssh = lambda cmd, timeout=40: (1, '')  # the alarm checks «session gone» over ssh: no network in a test
        self.screen, self.cards, self.status, self.spawned = DRAFT, [], ('shown', None), []
        bus.place_screen = lambda host, place: self.screen
        bus.stuck_send_card = lambda title, ctx, body: self.cards.append((title, ctx, body)) or 'card%d' % len(self.cards)
        bus.polar_card_choice = lambda card: self.status
        bus.handoff_spawn_remote = lambda c, old, new, s, text, *a, **k: self.spawned.append((old, new, text)) or (True, 'ok')
        self.session(A, host=bus.SERVER_LABEL, tmux='task-wa', title='Case Alpha')
        self.add('hola', 15)
        self.add('otra', 12)

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(bus, k, v)
        super().tearDown()

    def add(self, text, mins, sid_=A):
        with self.c:
            self.c.execute("INSERT INTO deliveries(session_id, host, text, ref, created_at, tries, outcome, place) "
                           "VALUES(?,?,?,?,?,?,?,?)", (sid_, bus.SERVER_LABEL, text, text, bus.ago_s(mins * 60), 4,
                                                       'queued: no free input box', 'task-wa'))

    def open_rows(self):
        return self.c.execute('SELECT * FROM deliveries WHERE done_at IS NULL').fetchall()

    def test_one_card_per_episode_with_reason_screen_and_messages(self):
        self.screen = DRAFT.replace('half a sentence', 'token=abc123secret')
        self.assertEqual(bus.stuck_sweep(self.c), [A])
        title, ctx, body = self.cards[0]
        self.assertEqual(title, 'La sesión Case Alpha no recibe mensajes: hay un borrador en la caja de entrada')
        self.assertIn('«hola»', body)
        self.assertIn('«otra»', body)
        self.assertIn('some output', body)
        self.assertNotIn('abc123secret', body)
        self.assertLessEqual(len(ctx), 280)
        self.assertEqual(bus.stuck_sweep(self.c), [])  # same episode: no second card
        self.assertEqual(len(self.cards), 1)

    def rings(self):
        rang = []
        p = mock.patch.object(bus, 'harness_alarm',
                              lambda k, t, x='', wait=True, repeat_min=None: rang.append((k, t, x, wait, repeat_min)) or True)
        p.start()
        self.addCleanup(p.stop)
        return rang

    def test_a_stuck_box_rings_the_phone_beside_the_card(self):
        rang = self.rings()
        bus.stuck_sweep(self.c)
        bus.stuck_sweep(self.c)
        self.assertEqual(len(rang), 1)
        key, title, text, wait, repeat = rang[0]
        self.assertEqual((key, wait, repeat), ('agent-bus:stuck:' + A[:8], False, 1))
        self.assertEqual(title, 'Se atoró «Case Alpha»: hay un borrador sin enviar en su caja')
        self.assertIn('2 mensaje(s) en espera', text)

    def test_messages_that_do_not_get_in_ring_with_the_same_key(self):
        rang = self.rings()
        with self.c:
            self.c.execute("UPDATE deliveries SET created_at=? WHERE text='hola'", (bus.ago_s(45 * 60),))
        saved = bus.polar_wake_card
        self.addCleanup(setattr, bus, 'polar_wake_card', saved)
        bus.polar_wake_card = lambda *a, **k: True
        self.assertEqual(bus.delivery_alarm(self.c), [A])
        self.assertEqual(bus.delivery_alarm(self.c), [])
        self.assertEqual([(r[0], r[4]) for r in rang], [('agent-bus:stuck:' + A[:8], bus.STUCK_PUSH_MIN)])
        self.assertIn('no le llegan mensajes desde hace más de 30 min', rang[0][1])
        self.assertIn('Entregar ahora', rang[0][2])

    def test_a_dialog_card_rings_and_its_retry_uses_the_quiet_time(self):
        rang = self.rings()
        for sent in (False, True):                                   # Polar did not take the first card
            bus.card_once(self.c, A, 'trust-question-card', lambda: sent)
            with self.c:
                self.c.execute("UPDATE events SET at=? WHERE type='trust-question-card' AND data LIKE '%false%'", (bus.ago_s(bus.CARD_RETRY_S + 5),))
        bus.card_once(self.c, A, 'trust-question-card', lambda: True)
        self.assertEqual([r[4] for r in rang], [1, bus.STUCK_PUSH_MIN])
        self.assertEqual(rang[0][1], 'Se atoró «Case Alpha»: pregunta si confías en su carpeta')
        bus.card_sent(self.c, A, 'start-question-card', True)
        self.assertEqual(len(rang), 3)
        bus.card_sent(self.c, A, 'other-card', True)
        self.assertEqual(len(rang), 3)

    def test_the_phone_never_shows_an_id_as_the_name(self):
        rang = self.rings()
        for title in ('', 'Claude Code', A[:8], 'task-wabcdef12'):
            with self.c:
                self.c.execute('UPDATE sessions SET title=? WHERE session_id=?', (title, A))
            bus.stuck_push(self.c, A, 'x', 'y')
        self.assertEqual({r[1] for r in rang}, {'Se atoró una sesión: x'})

    def test_reasons(self):
        for screen, word in ((DRAFT, 'borrador'), ('Do you want to proceed?\nEsc to cancel\n', 'pregunta o un permiso')):
            self.screen = screen
            with self.c:
                self.c.execute("DELETE FROM events WHERE type='stuck-card'")
            self.cards.clear()
            bus.stuck_sweep(self.c)
            self.assertIn(word, self.cards[0][0])

    def test_no_card_for_an_empty_or_unknown_screen(self):
        for screen in ('', '  \n', '???\nnothing known\n', '✻ Compacting conversation…\n', '⠋ Running hooks\n'):
            self.screen = screen
            self.assertEqual(bus.stuck_sweep(self.c), [], repr(screen))
        self.assertEqual(self.cards, [])
        bus.place_screen = lambda host, place: (_ for _ in ()).throw(RuntimeError('ssh'))
        self.assertEqual(bus.stuck_sweep(self.c), [])

    def test_secret_forms_are_stripped(self):
        for raw in ('postgresql://u:pw123@db.x/y', 'AKIA' + 'A1' * 8, 'Authorization: Basic abc123xyz',
                    'Bearer abc.def.ghi', 'xoxb-12345-abcdef', 'ghp_' + 'a' * 30, 'sk-abcdefghij12', 'password=hunter2'):
            self.assertNotIn(raw.split()[-1], bus.strip_secrets(f'x {raw} y'), raw)

    def test_no_card_when_working_young_known_prompt_or_empty_box(self):
        self.screen = WORKING
        self.assertEqual(bus.stuck_sweep(self.c), [])
        self.screen = f"x\n{BOX}\n❯ \n{BOX}\n"
        self.assertEqual(bus.stuck_sweep(self.c), [])
        self.screen = "Do you trust the files in this folder?\n❯ 1. Yes, proceed\n  2. No, exit\n"
        if bus.question_kind(self.screen):
            self.assertEqual(bus.stuck_sweep(self.c), [])
        with self.c:
            self.c.execute("UPDATE deliveries SET created_at=?", (bus.ago_s(120),))
        self.screen = DRAFT
        self.assertEqual(bus.stuck_sweep(self.c), [])
        self.assertEqual(self.cards, [])

    def test_delivery_alarm_does_not_double_the_card(self):
        self.add('viejo', 45)
        with self.c:
            self.c.execute("UPDATE deliveries SET created_at=? WHERE text='hola'", (bus.ago_s(45 * 60),))
        bus.stuck_sweep(self.c)
        carded = []
        saved = bus.polar_wake_card
        bus.polar_wake_card = lambda *a, **k: carded.append(a) or True
        try:
            self.assertEqual(bus.delivery_alarm(self.c), [])
        finally:
            bus.polar_wake_card = saved
        self.assertEqual(carded, [])

    def test_a_dead_stuck_card_does_not_silence_the_alarm(self):
        with self.c:
            self.c.execute("UPDATE deliveries SET created_at=? WHERE text='hola'", (bus.ago_s(45 * 60),))
        bus.stuck_sweep(self.c)
        self.status = ('discarded', None)
        bus.stuck_answers(self.c)
        carded = []
        saved = bus.polar_wake_card
        bus.polar_wake_card = lambda *a, **k: carded.append(a) or True
        try:
            self.assertEqual(bus.delivery_alarm(self.c), [A])
        finally:
            bus.polar_wake_card = saved

    def sweep_and_answer(self, status):
        bus.stuck_sweep(self.c)
        self.status = status
        return bus.stuck_answers(self.c)

    def test_answer_discard_closes_rows(self):
        self.sweep_and_answer(('chosen', 'descartar'))
        self.assertEqual(self.open_rows(), [])
        self.assertIn('discarded', self.c.execute('SELECT outcome FROM deliveries').fetchone()[0])
        self.assertEqual(bus.stuck_answers(self.c), [])  # answered once

    def test_answer_new_session_spawns_with_texts_and_line(self):
        self.sweep_and_answer(('chosen', 'nueva'))
        old, new, text = self.spawned[0]
        self.assertEqual(old, A)
        self.assertIn(f'La sesión {A} está parada; su tema era Case Alpha', text)
        self.assertIn('hola', text)
        self.assertIn('otra', text)
        self.assertEqual(self.open_rows(), [])
        self.assertEqual(self.c.execute('SELECT handoff_from FROM sessions WHERE session_id=?', (new,)).fetchone()[0], A)

    def test_discarded_expired_or_revised_card_records_no_answer_and_recards_after_six_hours(self):
        for st in (('discarded', None), ('expired', None), ('revise', None), ('chosen', 'otra')):
            with self.c:
                self.c.execute("DELETE FROM events")
            self.cards.clear()
            bus.stuck_sweep(self.c)
            self.status = st
            self.assertEqual(bus.stuck_answers(self.c), [])
            self.assertIsNone(bus.stuck_answer_for(self.c, A, 'card1'), st)
            self.assertEqual(len(self.open_rows()), 2)
            self.assertEqual(bus.stuck_sweep(self.c), [])  # not before 6 h
            with self.c:
                self.c.execute("UPDATE events SET at=? WHERE type='stuck-card'", (bus.ago_s(6 * 3600 + 60),))
            self.assertEqual(bus.stuck_sweep(self.c), [A], st)
            self.assertEqual(bus.stuck_sweep(self.c), [])  # and not twice

    def test_new_session_rows_closed_and_spawning_recorded_before_the_spawn(self):
        seen = []

        def spawn(c, old, new, s, text, *a, **k):
            seen.append((len(self.open_rows()),
                         c.execute("SELECT data FROM events WHERE type='stuck-answer'").fetchone()[0]))
            return True, 'ok'
        bus.handoff_spawn_remote = spawn
        self.sweep_and_answer(('chosen', 'nueva'))
        self.assertEqual(seen[0][0], 0)
        self.assertIn('spawning', seen[0][1])
        self.assertEqual(bus.stuck_answers(self.c), [])  # a later tick does not spawn again

    def test_failed_spawn_is_recorded_not_retried_and_one_card_tells_it(self):
        bus.handoff_spawn_remote = lambda *a, **k: (False, 'ssh down')
        self.sweep_and_answer(('chosen', 'nueva'))
        self.assertEqual(len(self.cards), 2)
        self.assertIn('no arrancó', self.cards[1][0])
        self.assertEqual(bus.stuck_answer_for(self.c, A, 'card1')['state'], 'failed')
        self.assertEqual(bus.stuck_answers(self.c), [])
        self.assertEqual(len(self.cards), 2)

    def test_failed_spawn_opens_the_texts_again_and_drops_the_stub_session(self):
        bus.handoff_spawn_remote = lambda *a, **k: (False, 'ssh down')
        before = self.c.execute("SELECT count(*) FROM sessions").fetchone()[0]
        self.sweep_and_answer(('chosen', 'nueva'))
        self.assertEqual(len(self.open_rows()), 2)  # not closed as «delivered»: they wait for the old session
        self.assertEqual(self.c.execute("SELECT count(*) FROM sessions").fetchone()[0], before)
        self.assertEqual(bus.stuck_sweep(self.c), [])  # still no second card for this episode

    def test_status_calls_are_capped_for_each_tick(self):
        calls = []
        bus.polar_card_choice = lambda card: calls.append(card) or ('shown', None)
        with self.c:
            for i in range(15):
                bus.event(self.c, A, 'stuck-card', {'delivery': 100 + i, 'card': f'k{i}', 'ids': []})
        bus.stuck_answers(self.c)
        self.assertEqual(len(calls), bus.STUCK_STATUS_MAX)

    def test_answer_wait_holds_cards_for_six_hours(self):
        self.sweep_and_answer(('chosen', 'esperar'))
        self.assertEqual(len(self.open_rows()), 2)
        self.assertEqual(bus.stuck_sweep(self.c), [])
        with self.c:
            self.c.execute("UPDATE events SET at=? WHERE type='stuck-answer'", (bus.ago_s(6 * 3600 + 60),))
        self.assertEqual(bus.stuck_sweep(self.c), [A])
        self.assertEqual(len(self.cards), 2)

    def test_pending_card_is_not_acted_on(self):
        self.assertEqual(self.sweep_and_answer(('shown', None)), [])
        self.assertEqual(len(self.open_rows()), 2)

    def test_refused_card_is_retried_later(self):
        bus.stuck_send_card = lambda *a: ''
        bus.stuck_sweep(self.c)
        self.assertEqual(bus.stuck_sweep(self.c), [])
        with self.c:
            self.c.execute("UPDATE events SET at=? WHERE type='stuck-card'", (bus.ago_s(bus.CARD_RETRY_S + 5),))
        bus.stuck_send_card = lambda *a: 'c9'
        self.assertEqual(bus.stuck_sweep(self.c), [A])


class LogChangeTest(Base):
    def test_same_message_is_logged_once_then_with_backoff(self):
        lines = []
        saved = bus.log_line
        bus.log_line = lines.append
        try:
            self.assertTrue(bus.log_change('k', 'box is not free'))
            self.assertFalse(bus.log_change('k', 'box is not free'))
            self.assertTrue(bus.log_change('k', 'another state'))      # a change logs at once
            self.assertTrue(bus.log_change('k', 'box is not free'))
            path = os.path.join(bus.state_dir(), 'log-throttle.json')
            st = json.load(open(path))
            st['k']['at'] -= bus.LOG_BACKOFF_FIRST + 1
            json.dump(st, open(path, 'w'))
            self.assertTrue(bus.log_change('k', 'box is not free'))   # backoff over
            self.assertFalse(bus.log_change('k', 'box is not free'))  # next backoff is longer
        finally:
            bus.log_line = saved
        self.assertEqual(len(lines), 4)

class WakeModeTest(Base):
    def test_reason_codes_and_event(self):
        self.session(A, parked_at='2026-11-27T00:00:00Z')
        s = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (A,)).fetchone()
        old = bus.FRESH_AFTER_S
        try:
            bus.FRESH_AFTER_S = 0
            w = {}
            self.assertIsNone(bus.fresh_wake(self.c, A, s, [], why=w))
            self.assertEqual(w['reason'], 'off')
            bus.FRESH_AFTER_S = 10 ** 9
            w = {}
            self.assertIsNone(bus.fresh_wake(self.c, A, s, [], why=w))
            self.assertEqual((w['reason'], w['parked_s'] > 0), ('short_park', True))
            self.session(B)
            sb = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (B,)).fetchone()
            w = {}
            bus.fresh_wake(self.c, B, sb, [], why=w)
            self.assertEqual(w['reason'], 'no_parked_at')
        finally:
            bus.FRESH_AFTER_S = old


if __name__ == '__main__':
    unittest.main()
