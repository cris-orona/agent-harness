"""agent-bus lineage, initiative deliver (C2, C4) and the stuck input box (H1)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402
from _phone import Phone  # noqa: E402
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
GHOST = f"some output\n{BOX}\n\x1b[39m❯\xa0\x1b[2mDecide the extra hour\x1b[0m\n{BOX}\n  auto mode on\n"  # a real capture, -e
GHOST_PLAIN = GHOST.replace('\x1b[39m', '').replace('\x1b[2m', '').replace('\x1b[0m', '')
PERMISSION = f"{BOX}\nBash command\n  rm -rf build\nDo you want to proceed?\n❯ 1. Yes\n  2. No\nEsc to cancel\n"
REAL = (f"⏺ Creating the file\n{BOX}\n Bash command\n Create empty probe file\n{'╌' * 30}\n touch /tmp/x\n{'╌' * 30}\n"
        " Do you want to proceed?\n ❯ 1. Yes\n   2. Yes, and always allow access to /tmp from this project\n   3. No\n"
        " tab to amend · esc to cancel\n")  # Claude Code 2.1.358
WORKING = "Thinking…\n✻ Working (12s · esc to interrupt)\n"


class StuckBoxTest(Base):
    def setUp(self):
        super().setUp()
        self.saved = {k: getattr(bus, k) for k in ('place_screen', 'stuck_send_card', 'polar_card_choice',
                                                    'handoff_spawn_remote', 'ssh')}
        bus.ssh = lambda cmd, timeout=40: (1, '')  # the alarm checks «session gone» over ssh: no network in a test
        self.screen, self.cards, self.status, self.spawned = DRAFT, [], ('shown', None), []
        bus.place_screen = lambda host, place, color=False: self.screen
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

    NOTICE = 'Release desk (info): db#3687 is in production via db#3700 at 05:12Z.'

    def notices(self, *texts, **cols):
        """Replace the queue of A by these texts from coord-tick."""
        with self.c:
            self.c.execute('DELETE FROM deliveries')
        for i, t in enumerate(texts):
            self.add(t, 20 - i)
        with self.c:
            for k, v in dict({'source': 'coord-tick'}, **cols).items():
                self.c.execute(f'UPDATE deliveries SET {k}=?', (v,))

    def rules(self):
        return [json.loads(r[0]) for r in self.c.execute("SELECT data FROM events WHERE type='auto-rule'")]

    def test_pure_notices_close_with_a_record_and_no_card(self):
        self.notices(self.NOTICE, 'Release desk (info): app#256 is in production at 10:41 CST.')
        self.assertEqual(bus.stuck_sweep(self.c), [])
        self.assertEqual((self.cards, self.open_rows()), ([], []))
        self.assertEqual([r['rule'] for r in self.rules()], ['stuck-notice'] * 2)
        self.assertEqual(self.rules()[0]['text'], self.NOTICE)

    def test_a_message_beside_a_notice_still_gets_its_card(self):
        self.notices(self.NOTICE, 'Continúa donde ibas')
        self.assertEqual(bus.stuck_sweep(self.c), [A])
        self.assertEqual([r['text'] for r in self.open_rows()], ['Continúa donde ibas'])
        self.assertIn('Continúa donde ibas', self.cards[0][2])
        self.assertNotIn('Release desk', self.cards[0][2])
        self.assertEqual(bus.stuck_sweep(self.c), [])  # one card
        self.assertEqual(len(self.cards), 1)

    def test_a_message_that_came_just_now_gets_no_card_yet(self):
        self.notices(self.NOTICE)
        self.add('Continúa donde ibas', 1)
        self.assertEqual(bus.stuck_sweep(self.c), [])
        self.assertEqual((self.cards, [r['text'] for r in self.open_rows()]), ([], ['Continúa donde ibas']))

    def test_a_notice_the_session_waits_for_keeps_its_card(self):
        self.notices(self.NOTICE)
        with self.c:
            self.c.execute("INSERT INTO waits(session_id, kind, key, about, created_at, met_at) VALUES(?,?,?,?,?,?)",
                           (A, 'prod', 'db#3687', 'x', bus.now(), bus.now()))
        self.assertEqual(bus.stuck_sweep(self.c), [A])
        self.assertEqual(len(self.open_rows()), 1)

    def test_an_info_mark_alone_is_no_pure_notice(self):
        for text in ('Polar (info): your request 055c38b40fa8 «Correr» → elegiste «run».',
                     'Owner step ready (info): app#272 — Approve and set a flag. You own it.',
                     self.NOTICE + ' Owner: check the preview.', self.NOTICE + '\nContinúa donde ibas'):
            self.assertFalse(bus.pure_notice({'text': text, 'source': 'coord-tick', 'wait': None}), text)
        self.assertFalse(bus.pure_notice({'text': self.NOTICE, 'source': 'coord-tick', 'wait': 'prod:db#3687'}))
        self.assertFalse(bus.pure_notice({'text': self.NOTICE, 'source': None, 'wait': None}))  # another session wrote it

    def test_a_notice_in_a_running_try_stays(self):
        self.notices(self.NOTICE, lease_at=bus.now())
        bus.stuck_sweep(self.c)
        self.assertEqual(len(self.open_rows()), 1)

    def test_the_off_switch_brings_the_notice_card_back(self):
        self.notices(self.NOTICE)
        open(os.path.join(bus.state_dir(), 'ask-owner-waits'), 'w').close()
        self.assertEqual(bus.stuck_sweep(self.c), [A])
        self.assertEqual(len(self.open_rows()), 1)

    KEY = 'agent-bus:stuck:' + A[:8]

    def phone(self):
        phone = Phone()
        p = mock.patch.object(bus, 'harness_alarm', lambda k, t='', x='', wait=True, repeat_min=None, end=False, url=None:
                              self.assertIs(wait, False) or phone.call(k, t, repeat_min, end=end, now=self.t))
        p.start()
        self.addCleanup(p.stop)
        self.t = 1e9
        return phone

    def test_a_stuck_box_rings_the_phone_beside_the_card(self):
        phone = self.phone()
        bus.stuck_sweep(self.c)
        bus.stuck_sweep(self.c)
        self.assertEqual([r[:2] for r in phone.rang], [
            (self.KEY, 'Se atoró «Case Alpha» en el servidor: hay un borrador sin enviar en su caja')])

    def late(self, screen):
        """One look of delivery_alarm at a message that waits for 45 min. Returns the sessions with a card."""
        self.screen = screen
        with self.c:
            self.c.execute("UPDATE deliveries SET created_at=? WHERE text='hola'", (bus.ago_s(45 * 60),))
        with mock.patch.object(bus, 'polar_wake_card', lambda *a, **k: True):
            return bus.delivery_alarm(self.c)

    def test_a_late_message_rings_only_when_the_screen_waits_for_him(self):
        for screen, rings in ((WORKING, 0), ('', 0), ('nothing known\n', 0), (f'x\n{BOX}\n❯ \n{BOX}\n', 0),
                              (PERMISSION + WORKING, 0), (PERMISSION, 1), (DRAFT, 1)):
            with self.subTest(screen=screen), self.c:
                self.c.execute('DELETE FROM waits')
                self.c.execute('DELETE FROM events')
            phone = self.phone()
            self.assertEqual(self.late(screen), [A], screen)       # the card goes out in each case
            self.assertEqual(len(phone.rang), rings, screen)

    def test_a_dialog_rings_at_each_look_and_a_failed_push_goes_again(self):
        phone = self.phone()
        phone.ok = False
        for _ in range(2):
            bus.card_once(self.c, A, 'trust-question-card', lambda: True)
        self.assertEqual(len(phone.rang), 2)
        phone.ok = True
        for _ in range(3):
            bus.card_once(self.c, A, 'trust-question-card', lambda: True)
        self.assertEqual(len(phone.rang), 3)
        self.assertEqual(phone.rang[0][1], 'Se atoró «Case Alpha» en el servidor: pregunta si confías en su carpeta')
        bus.card_sent(self.c, A, 'other-card', True)
        self.assertEqual(len(phone.calls), 5)

    def test_the_phone_says_which_session_and_which_machine(self):
        name = bus.ensure_name(self.c, A)
        self.assertTrue(name)
        for title, host, want in (
                ('', bus.SERVER_LABEL, f'la sesión {name} en el servidor'), ('Claude Code', 'local', f'la sesión {name} en tu laptop'),
                (A[:8], bus.SERVER_LABEL, f'la sesión {name} en el servidor'), ('task-wabcdef12', bus.SERVER_LABEL, f'la sesión {name} en el servidor'),
                ('Pago de «Acme» fix_retro', 'local', '«Pago de "Acme" fix_retro» en tu laptop'),
                ('task-wabcdef12 Tarifas de Acme', bus.SERVER_LABEL, '«Tarifas de Acme» en el servidor')):
            with self.c:
                self.c.execute('UPDATE sessions SET title=?, host=? WHERE session_id=?', (title, host, A))
            self.assertEqual(bus.push_name(self.c, A), want)

    def watch(self, minutes, screen):
        self.t = 1e9 + minutes * 60
        with mock.patch.object(bus, 'server_screens', lambda: {'task-wa': screen}):
            return bus.stuck_watch(self.c, self.t)

    def close_rows(self):
        with self.c:
            self.c.execute('UPDATE deliveries SET done_at=?', (bus.now(),))

    def test_a_dialog_with_an_empty_queue_rings_after_5_minutes(self):
        phone = self.phone()
        self.close_rows()
        self.assertEqual([self.watch(m, PERMISSION) for m in (0, 2, 4)], [[], [], []])
        self.assertEqual(phone.rang, [])
        self.assertEqual([self.watch(m, PERMISSION) for m in (6, 12, 200)], [[A]] * 3)
        self.assertEqual([r[:2] for r in phone.rang],
                         [(self.KEY, 'Se atoró «Case Alpha» en el servidor: pide permiso (Bash command)')])

    def laptop(self, screen, status='blocked'):
        """One look of the laptop. None: Herdr does not answer. 'gone': the pane is closed."""
        agents = None if screen is None else {} if screen == 'gone' else {A: ('p1', status, True)}
        self.screen = screen or ''
        with mock.patch.object(bus, 'laptop_agents', lambda: agents):
            return bus.laptop_dialogs(self.c)

    def far_watch(self, minutes):
        """One look of the server, this many minutes from now, with no screen of its own."""
        self.t = bus.time.time() + minutes * 60
        with mock.patch.object(bus, 'server_screens', lambda: {}):
            return bus.stuck_watch(self.c, self.t)

    def on_laptop(self):
        self.close_rows()
        with self.c:
            self.c.execute("UPDATE sessions SET host='local'")
        return self.phone()

    def test_a_laptop_dialog_rings_from_the_server_with_the_tool_and_the_request(self):
        phone, texts = self.on_laptop(), []
        fake = bus.harness_alarm
        with mock.patch.object(bus, 'harness_alarm', lambda k, t='', x='', **kw: texts.append(x) or fake(k, t, x, **kw)):
            self.assertEqual(self.laptop(REAL), [A])
            self.assertEqual(self.laptop(REAL), [])                 # a second look writes nothing
            self.assertEqual([self.far_watch(m) for m in (1, 4)], [[], []])
            self.assertEqual([self.far_watch(m) for m in (6, 30)], [[A]] * 2)   # the laptop sleeps: no more looks
        self.assertEqual([r[:2] for r in phone.rang],
                         [(self.KEY, 'Se atoró «Case Alpha» en tu laptop: pide permiso (Bash command)')])
        self.assertEqual(texts[0], 'Create empty probe file. Está parada hasta que contestes.')   # never the command

    def test_a_subagent_that_asks_is_named_and_the_session_is_not_called_stopped(self):
        self.on_laptop()
        texts = []
        with mock.patch.object(bus, 'harness_alarm', lambda k, t='', x='', **kw: texts.append((t, x))):
            self.laptop(REAL.replace('Bash command', 'Bash command · from the general-purpose agent'))
            self.far_watch(6)
        self.assertEqual(texts, [('Se atoró «Case Alpha» en tu laptop: un subagente pide permiso (Bash command)',
                                  'Create empty probe file. Ese subagente espera hasta que contestes.')])

    def test_a_laptop_dialog_that_closed_does_not_ring(self):
        phone = self.on_laptop()
        for after in (WORKING, 'gone'):
            self.laptop(PERMISSION)
            self.assertEqual(self.laptop(None), [])                 # Herdr did not answer: nothing changes
            self.assertEqual(self.laptop(''), [])                   # nor when the pane was not read
            self.assertEqual(self.laptop(after), [A])
            self.assertEqual(self.far_watch(30), [])
        self.laptop(PERMISSION)
        os.remove(os.path.join(self.tmp.name, 'laptop-dialogs.json'))
        self.assertEqual(self.laptop(WORKING), [A])                 # a lost file leaves no open row
        self.laptop(PERMISSION)
        with self.c:
            self.c.execute('UPDATE sessions SET ended_at=?', (bus.now(),))
        self.assertEqual(self.far_watch(30), [])
        self.assertEqual(phone.rang, [])

    def test_a_dialog_ends_when_herdr_quits_and_opens_again_with_it(self):
        phone = self.on_laptop()
        gone = os.path.join(self.tmp.name, 'laptop-herdr-gone')
        self.laptop(PERMISSION)
        self.assertEqual(self.laptop(None), [])
        self.assertEqual(self.laptop(PERMISSION), [])               # it answers again: the count starts anew
        self.assertFalse(os.path.exists(gone))
        self.assertEqual(self.laptop(None), [])
        old = bus.time.time() - (bus.HERDR_GONE_MIN + 1) * 60
        Path(gone).write_text(str(old))
        os.utime(gone, (old, old))
        self.assertEqual(self.laptop(None), [])                     # the laptop slept between two looks
        Path(gone).write_text(str(old))
        self.assertEqual(self.laptop(None), [A])
        self.assertEqual(self.laptop(None), [])
        self.assertEqual([self.far_watch(m) for m in (6, 400)], [[], []])
        self.assertEqual(phone.rang, [])
        self.assertEqual(self.laptop(PERMISSION), [A])              # Herdr is back, and the dialog is still there

    def test_a_laptop_draft_or_a_pane_that_works_writes_nothing(self):
        self.on_laptop()
        self.assertEqual(self.laptop(DRAFT), [])
        self.assertEqual(self.laptop(PERMISSION, status='working'), [])
        self.assertEqual(bus.laptop_stops(self.c), {})

    def test_the_bus_keeps_no_secret_of_a_laptop_dialog(self):
        self.on_laptop()
        for screen in (PERMISSION.replace('rm -rf build', 'deploy --as abc123xyz'), REAL.replace('touch /tmp/x', 'deploy abc123xyz')):
            self.laptop(screen)
            rows = [r[0] for r in self.c.execute("SELECT data FROM events WHERE type='dialog-open'")]
            self.assertIn('pide permiso', rows[-1])
            self.assertNotIn('abc123xyz', ''.join(rows))

    def test_an_answered_dialog_of_a_laptop_that_is_away_stops_ringing(self):
        self.on_laptop()
        self.laptop(REAL)
        with mock.patch.object(bus, 'laptop_away', lambda c, after=None: True):
            self.assertEqual([self.far_watch(m) for m in (6, 60, 400)], [[A], [], []])
        self.assertEqual(self.far_watch(401), [A])                  # it is back and the dialog is still open

    def test_a_failed_read_of_the_server_does_not_stop_the_laptop_rings(self):
        self.on_laptop()
        self.laptop(REAL)
        self.t = bus.time.time() + 360
        with mock.patch.object(bus, 'server_screens', lambda: None):
            self.assertEqual(bus.stuck_watch(self.c, self.t), [A])
            with self.c:
                self.c.execute("UPDATE sessions SET host=?", (bus.SERVER_LABEL,))
            before = json.loads(Path(self.tmp.name, 'stuck-watch.json').read_text())
            self.assertEqual(bus.stuck_watch(self.c, self.t), [])
            self.assertEqual(json.loads(Path(self.tmp.name, 'stuck-watch.json').read_text()), before)

    def test_dialog_words(self):
        mcp = 'claude-artifacts - read_all_comments(slug: "x") (MCP)'
        for own, want in (
                (f'Tool use\n{mcp}\nDo you want to proceed?\n1. Yes\n2. No', ('pide permiso (Tool use)', 'claude-artifacts - read_all_comments')),
                ('Tool use · from the general-purpose agent\nClaude Artifacts — Read this artifact Tool: (MCP)\nslug "D9"\n'
                 'Do you want to proceed?\n1. Yes\n2. No',
                 ('un subagente pide permiso (Tool use)', 'Claude Artifacts — Read this artifact')),
                ('Do you want to proceed?\n1. Yes\n2. No', ('pide permiso', '')),
                ('Edit file\nsrc/a.py\n╌╌╌╌\n1 KEY=x\n╌╌╌╌\nDo you want to make this edit to a.py?\n1. Yes\n2. No',
                 ('pide permiso (Edit file)', 'src/a.py · Do you want to make this edit to a.py?')),
                ('☐ Color\nWhich color?\n1. Red\n2. Blue', ('espera una respuesta tuya', 'Color · Which color?')),
                ('', ('espera una respuesta tuya', ''))):
            self.assertEqual(bus.dialog_words(own), want)

    def test_no_part_of_a_command_reaches_the_phone(self):
        # a command with a frame line, a numbered list or a question of its own; a title with a suffix; arguments
        end, rule, ask = '\n❯ 1. Yes\n  2. No\nEsc to cancel\n', '╌' * 20, 'Do you want to proceed?'
        for body in (f'Bash command\nWrite notes\n{rule}\ncat <<E\n{BOX}\npin HUNTERX\n1. first\nE\n{rule}\n{ask}',
                     f'Bash command\nWrite notes\n{rule}\ncat <<E\npin HUNTERX\n1. HUNTERX\n2. HUNTERX\nE\n{rule}\n{ask}',
                     f'Bash command (unsandboxed)\nmysql -pHUNTERX db <<E\n1. first\n{ask}',
                     f'Create file\nnotes.md\n{rule}\npin HUNTERX\n1. first\n{rule}\nDo you want to create notes.md?',
                     f'Bash command\nGet it\n{rule}\n{BOX}\nfetch HUNTERX\n{rule}\n{ask}',
                     f'Tool use\nsrv - call(pin: "HUNTERX")\npin: HUNTERX\n{rule}\n{ask}',
                     f'Fetch\nhttps://x.test/?k=HUNTERX\n{rule}\nDo you want to allow Claude to fetch this content?',
                     f'Tool use\ntail -f x -pHUNTERX\nWatch log\n{ask}',
                     f'Bash command\nmysql -pHUNTERX\n{rule}\nDesc\n{ask}',
                     f'Tool use · from the x agent\nA b — Read it HUNTERX: (MCP)\npin: HUNTERX\n{ask}',
                     f'Bash command · from the x agent\nmysql -pHUNTERX\n{rule}\nDesc\n{ask}',
                     f'New title\nHUNTERX\n{ask}', 'HUNTERX\nContinue?'):
            with self.subTest(body):
                own = bus.open_dialog(f'{BOX}\n{body}{end}')
                self.assertTrue(own)
                self.assertNotIn('HUNTERX', ' '.join(bus.dialog_words(own)))

    def test_the_next_stop_rings_again_after_the_screen_moved(self):
        phone = self.phone()
        self.close_rows()
        for m in (0, 11):
            self.watch(m, PERMISSION)
        self.watch(20, WORKING)
        self.assertEqual(phone.st[self.KEY][1], True)               # over
        for m in (25, 36, 40):
            self.watch(m, PERMISSION)
        self.assertEqual(len(phone.rang), 1)                        # one in 30 minutes
        self.watch(42, PERMISSION)
        self.assertEqual(len(phone.rang), 2)

    def test_another_dialog_is_a_new_stop_and_a_clock_on_the_screen_is_not(self):
        phone = self.phone()
        self.close_rows()
        for m in (0, 11):
            self.watch(m, PERMISSION)
        other = PERMISSION.replace('build', 'dist')
        for m in (50, 51, 54):
            self.watch(m, other)
        self.assertEqual(len(phone.rang), 1)                        # the new one waits its own 5 minutes
        self.watch(61, other)
        self.assertEqual(len(phone.rang), 2)

    def test_a_dialog_with_changing_lines_around_it_rings_once_at_5_minutes(self):
        self.close_rows()
        for name, dialog in (('ruled', PERMISSION), ('no rule', PERMISSION.split('\n', 1)[1])):
            with self.subTest(name):
                phone = self.phone()
                p = os.path.join(self.tmp.name, 'stuck-watch.json')
                if os.path.exists(p):
                    os.remove(p)
                looks = [0, 2, 3, 4] + list(range(5, 360, 3))
                for m in looks:  # a spinner and a counter above, a clock below, and the cursor on another row
                    moved = dialog if m % 2 else dialog.replace('❯ 1.', '  1.').replace('  2.', '❯ 2.')
                    self.watch(m, f'✻ Crunched {m}s · {m * 7} tokens\n{moved}\n{m} min\n')
                    self.assertEqual(len(phone.rang), 0 if m < 5 else 1, m)
                self.assertFalse([c for c in phone.calls if c[3]])      # the episode did not end
                self.watch(372, dialog)
                self.assertEqual(len(phone.rang), 2)                # still there after 6 h: again

    def test_an_old_question_above_a_shell_prompt_is_not_a_stop(self):
        for end in ('me@server repo % \n', 'me@server repo % ls\nREADME.md\n', '$ \n', '❯ \n', '❯ ls\n',
                    'Resume this session with:\nclaude --resume 1234\n'):
            with self.subTest(end=end):
                self.assertIsNone(bus.screen_stop(PERMISSION + end))
        for text in ('Do you want to proceed?\nEsc to cancel\n', 'I asked: do you want this? (y/n)\n❯ \n',
                     '1. Yes\n2. No\n', PERMISSION + 'line\n' * 20):
            self.assertIsNone(bus.screen_stop(text), text)

    def test_the_dialogs_of_the_cli_are_a_stop(self):
        ask = (f'{BOX}\n ☐ Color\n\nWhich color?\n\n❯ 1. Red\n     The warm one\n  2. Blue\n     The cold one\n  3. Type something.\n'
               f'{BOX}\n  4. Chat about this\n\nEnter to select · ↑/↓ to navigate · Esc to cancel\n')
        plan = ' Would you like to proceed?\n\n   1. Yes, and auto-accept edits\n ❯ 2. No, keep planning\n\n ctrl-g to edit\n'
        bare = ' A server asks\n\n ❯ No\n   Yes\n\n Enter to confirm · Esc to cancel\n'
        for screen in (PERMISSION, ask, plan, bare):
            self.assertEqual(bus.screen_stop(screen), ('question', 'espera una respuesta tuya'), screen)
        self.assertIn('Which color?', bus.open_dialog(ask))
        self.assertIn('Chat about this', bus.open_dialog(ask))

    def test_a_dim_suggestion_is_not_a_draft(self):
        typed = GHOST.replace('\x1b[2m', '')
        coloured = GHOST.replace('\x1b[2m', '\x1b[38;5;2m')               # colour number 2 is not «dim»
        for raw, stop in ((GHOST, None), (typed, 'draft'), (coloured, 'draft'), (GHOST_PLAIN, 'draft')):
            got = bus.screen_stop(bus.plain_screen(raw))
            self.assertEqual(got and got[0], stop, repr(raw))
        self.assertEqual(bus.plain_screen('\x1b[2mEsc to cancel\x1b[0m'), 'Esc to cancel')  # dim text elsewhere stays
        self.assertEqual(bus.plain_screen(DRAFT), DRAFT)

    def test_the_sweeps_read_the_box_with_its_colours(self):
        bus.place_screen = lambda host, place, color=False: GHOST if color else GHOST_PLAIN
        phone = self.phone()
        self.assertEqual(bus.stuck_sweep(self.c), [])
        with self.c:
            self.c.execute("UPDATE deliveries SET created_at=? WHERE text='hola'", (bus.ago_s(45 * 60),))
        with mock.patch.object(bus, 'polar_wake_card', lambda *a, **k: True):
            self.assertEqual(bus.delivery_alarm(self.c), [A])              # the card goes out, the phone stays quiet
        self.assertEqual((phone.rang, self.cards), ([], []))
        cmds = []
        with mock.patch.object(bus, 'ssh', lambda cmd, timeout=40: cmds.append(cmd) or (0, f'{bus.SCREEN_MARK}task-wa\n{GHOST}')):
            self.assertIsNone(bus.screen_stop(bus.server_screens()['task-wa']))
        self.assertIn('capture-pane -p -e ', cmds[0])

    def test_no_ring_when_parked_busy_waiting_on_polar_or_only_a_draft(self):
        phone = self.phone()
        self.close_rows()
        for m in (0, 11):
            self.watch(m, PERMISSION + WORKING)
            self.watch(m, DRAFT)                                    # with an empty queue a person types there
            self.watch(m, '')
        for sql in ("UPDATE sessions SET parked_at='2026-12-01T00:00:00Z'",
                    "INSERT INTO waits(session_id, kind, key, created_at) VALUES('%s','polar','k','2026-12-01T00:00:00Z')" % A):
            with self.c:
                self.c.execute(sql)
            for m in (100, 111):
                self.watch(m, PERMISSION)
            with self.c:
                self.c.execute('UPDATE sessions SET parked_at=NULL')
        with self.c:
            self.c.execute("UPDATE waits SET met_at='2026-12-02T00:00:00Z'")
        self.assertEqual(phone.rang, [])
        for m in (200, 211):
            self.watch(m, PERMISSION)
        self.assertEqual(len(phone.rang), 1)

    def test_server_screens_reads_every_session_in_one_call(self):
        out = f'{bus.SCREEN_MARK}task-wa\nline 1\nline 2\n{bus.SCREEN_MARK}task-wb\n'
        with mock.patch.object(bus, 'ssh', lambda cmd, timeout=40: (0, out)):
            self.assertEqual(bus.server_screens(), {'task-wa': 'line 1\nline 2', 'task-wb': ''})
        self.assertIsNone(bus.server_screens())
        with mock.patch.object(bus, 'server_screens', lambda: None):
            self.assertEqual(bus.stuck_watch(self.c), [])

    def test_reasons(self):
        for screen, word in ((DRAFT, 'borrador'), (PERMISSION, 'pregunta o un permiso')):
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
                    'Bearer abc.def.ghi', 'xoxb-12345-abcdef', 'ghp_' + 'a' * 30, 'sk-abcdefghij12', 'password=hunter2',
                    'AWS_SECRET_ACCESS_KEY=zzz9', 'SERVICE_ROLE_KEY=zzz9', '{"password": "zzz9"}', '--password zzz9',
                    'curl -u me:zzz9'):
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


class LeaderNoticeTest(Base):
    """The live leader hears once of a stuck session (stuck_watch) and of a model limit on the laptop."""
    NOW, KEY = 1e9, StuckBoxTest.KEY
    # the helpers of StuckBoxTest, without its tests
    phone, watch, close_rows, laptop, far_watch, add = (getattr(StuckBoxTest, k) for k in (
        'phone', 'watch', 'close_rows', 'laptop', 'far_watch', 'add'))

    def setUp(self):
        super().setUp()
        p = mock.patch.object(bus, 'place_screen', lambda host, place, color=False: self.screen)
        p.start()
        self.addCleanup(p.stop)
        self.screen = ''
        self.session(A, host=bus.SERVER_LABEL, tmux='task-wa', title='Case Alpha')
        self.ring = self.phone()
        self.session(B, host=bus.SERVER_LABEL, tmux='task-lead', title='Líder')
        self.assertEqual(bus.lane_take(self.c, 'leader', B)[0], 0)
        self.acct = os.path.join(self.tmp.name, 'account.json')
        for p in (mock.patch.dict(os.environ, {'AGENT_BUS_ACCOUNT_STATE': self.acct}),
                  mock.patch.object(bus, 'herdr_json', self.no_key), mock.patch.object(bus, 'answer_limit_screen', self.no_key)):
            p.start()
            self.addCleanup(p.stop)

    def no_key(self, *a, **k):
        self.fail('a notice must not press a key or call Herdr: %r' % (a,))

    def told(self):
        return self.c.execute("SELECT * FROM deliveries WHERE source='agent-bus' ORDER BY id").fetchall()

    def test_a_stuck_server_session_is_told_once_for_each_stop(self):
        for m in (0, 4):
            self.watch(m, PERMISSION)
        self.assertEqual(self.told(), [])                           # not before the phone rings
        for m in (6, 12, 400):
            self.watch(m, PERMISSION)
        row, = self.told()
        self.assertEqual((row['session_id'], row['live_only'], row['done_at']), (B, 1, None))
        self.assertIn('«Case Alpha» en el servidor (%s)' % A[:8], row['text'])
        self.assertIn('pide permiso', row['text'])
        self.assertIn('lo contesta el dueño, no tú', row['text'])
        for m in (410, 416):
            self.watch(m, PERMISSION.replace('build', 'dist'))      # another dialog
        self.assertEqual(len(self.told()), 2)
        self.watch(420, WORKING)
        for m in (430, 436):
            self.watch(m, PERMISSION)                               # the first dialog again: a new stop
        self.assertEqual(len(self.told()), 3)

    def test_a_stuck_laptop_session_is_told_once_from_the_server(self):
        with self.c:
            self.c.execute("UPDATE sessions SET host='local' WHERE session_id=?", (A,))
        self.laptop(REAL)
        for m in (1, 6, 30):
            self.far_watch(m)
        row, = self.told()
        self.assertIn('en tu laptop', row['text'])

    def test_a_session_at_the_switch_to_opus_menu_is_told_with_its_reason_and_gets_no_key(self):
        menu = ("  You've reached your Fable limit\n  ❯ Switch to Opus 5.5 and continue\n    Continue with Fable 5.2\n"
                "  Enter to confirm · Esc to cancel\n")
        with mock.patch.object(bus, 'press_key', side_effect=AssertionError('a key')):
            for m in (0, 6, 30):
                self.watch(m, menu)
        row, = self.told()
        self.assertIn('se agotó su modelo', row['text'])

    def test_a_model_limit_is_told_also_when_the_session_waits_on_polar(self):
        menu = ("  You've reached your Fable limit\n  ❯ Switch to Opus 5.5 and continue\n    Continue with Fable 5.2\n"
                "  Enter to confirm · Esc to cancel\n")
        with self.c:
            self.c.execute("INSERT INTO waits(session_id, kind, key, created_at) VALUES(?,'polar','k',?)", (A, bus.now()))
        for m in (0, 6):
            self.watch(m, menu)
        self.assertEqual(len(self.told()), 1)
        self.close_rows()
        fable = menu.replace('  ❯ Switch', '    Switch').replace('    Continue', '  ❯ Continue')
        for m in (20, 26):
            self.watch(m, fable)                                    # the cursor on the other row
        self.assertIn('se agotó su modelo', self.told()[-1]['text'])
        self.assertEqual(len(self.told()), 2)

    def test_the_leader_is_not_told_about_itself(self):
        with mock.patch.object(bus, 'server_screens', lambda: {'task-lead': PERMISSION}):
            rang = [bus.stuck_watch(self.c, self.t + m * 60) for m in (0, 6)]
        self.assertEqual(rang, [[], [B]])                           # the phone still rings
        self.assertEqual(self.told(), [])

    def test_no_live_leader_gets_nothing_and_the_next_one_hears_it(self):
        with self.c:
            self.c.execute('UPDATE sessions SET parked_at=? WHERE session_id=?', (bus.now(), B))
        for m in (0, 6):
            self.watch(m, PERMISSION)
        with self.c:
            self.c.execute('UPDATE sessions SET parked_at=NULL, ended_at=? WHERE session_id=?', (bus.now(), B))
        self.assertEqual(self.watch(7, PERMISSION), [A])
        self.assertEqual(self.told(), [])
        self.session(C, host=bus.SERVER_LABEL, tmux='task-new')
        self.assertEqual(bus.lane_take(self.c, 'leader', C)[0], 0)
        for m in (8, 9):
            self.watch(m, PERMISSION)
        self.assertEqual([r['session_id'] for r in self.told()], [C])

    def test_a_notice_that_fails_does_not_stop_the_ring_and_goes_later(self):
        with mock.patch.object(bus, 'delivery_add', side_effect=RuntimeError('x')):
            self.assertEqual([self.watch(m, PERMISSION) for m in (0, 6)], [[], [A]])
        self.assertEqual(self.told(), [])
        self.watch(7, PERMISSION)
        self.assertEqual(len(self.told()), 1)

    def limit(self, minutes, *, agents=None, **scoped):
        """One look of the laptop, `minutes` after NOW. scoped: session letter -> changes to its record, None = no record."""
        rec = {sid(k): dict({'at': self.NOW, 'model': 'Fable', 'account': 'uno', 'until': self.NOW + 86400}, **v)
               for k, v in scoped.items() if v is not None}
        with open(self.acct, 'w') as fh:
            json.dump({'current': 'uno', 'scoped': rec}, fh)
        before = Path(self.acct).read_text()
        live = {s: ('p1', 'blocked', True) for s in (A, C)} if agents is None else agents
        with mock.patch.object(bus, 'laptop_agents', lambda: live):
            out = bus.laptop_model_limits(self.c, self.NOW + minutes * 60)
        self.assertEqual(Path(self.acct).read_text(), before)            # no other account, no other model
        return out

    def on_two_laptop_sessions(self):
        self.session(A, host='local')
        self.session(C, host='local', title='Otra tarea')

    def test_a_model_limit_on_the_laptop_is_told_once_in_one_message(self):
        self.on_two_laptop_sessions()
        self.assertEqual(self.limit(9, a={}, c={}), [])
        self.assertEqual(self.limit(11, a={}, c={}), [A, C])
        self.assertEqual(self.limit(300, a={}, c={}), [])
        row, = self.told()
        self.assertEqual((row['session_id'], row['live_only']), (B, 1))
        for words in ('2 sesión(es)', A[:8], C[:8], 'Fable de la cuenta uno', 'el bus no cambió de modelo ni de cuenta'):
            self.assertIn(words, row['text'])
        self.assertEqual(self.limit(310), [])                       # it worked again: the record is gone
        self.assertEqual(self.limit(330, a={'at': self.NOW + 315 * 60}), [A])
        self.assertEqual(len(self.told()), 2)

    def test_a_session_that_works_is_closed_parked_or_past_its_reset_is_not_told(self):
        self.on_two_laptop_sessions()
        self.assertEqual(self.limit(11, a={}, agents={A: ('p1', bus.HERDR_WORKING, True)}), [])
        self.assertEqual(self.limit(12, a={}, agents={}), [])
        self.assertEqual(self.limit(13, a={'until': self.NOW + 60}), [])
        with self.c:
            self.c.execute('UPDATE sessions SET parked_at=? WHERE session_id=?', (bus.now(), A))
        self.assertEqual(self.limit(14, a={}), [])
        self.assertEqual(self.told(), [])

    def test_a_model_limit_waits_for_a_live_leader(self):
        self.on_two_laptop_sessions()
        with self.c:
            self.c.execute('UPDATE sessions SET parked_at=? WHERE session_id=?', (bus.now(), B))
        self.assertEqual(self.limit(11, a={}), [])
        with self.c:
            self.c.execute('UPDATE sessions SET parked_at=NULL WHERE session_id=?', (B,))
        self.assertEqual(self.limit(12, a={}), [A])

    def test_the_same_limit_after_a_new_try_is_quiet_and_another_account_is_a_new_stop(self):
        self.on_two_laptop_sessions()
        self.limit(11, a={})
        self.assertEqual(self.limit(60, a={'at': self.NOW + 40 * 60}), [])
        self.assertEqual(self.limit(80, a={'at': self.NOW + 65 * 60, 'account': 'dos'}), [A])

    def test_a_leader_that_is_stopped_too_does_not_hold_back_the_others(self):
        self.on_two_laptop_sessions()
        self.session(B, host='local')
        self.assertEqual(self.limit(11, a={}, b={}, agents={s: ('p1', 'blocked', True) for s in (A, B)}), [A])
        self.assertNotIn(B[:8], self.told()[0]['text'])

    def test_a_notice_that_the_leader_did_not_get_goes_to_the_next_one(self):
        self.on_two_laptop_sessions()
        self.limit(11, c={})
        self.session(A, host=bus.SERVER_LABEL)
        for m in (0, 6):
            self.watch(m, PERMISSION)
        self.assertEqual(len(self.told()), 2)
        with self.c:                                                # typed: nothing more, also with another leader
            self.c.execute("UPDATE deliveries SET done_at=?, outcome='delivered to x'", (bus.now(),))
        self.watch(7, PERMISSION)
        self.assertEqual(self.limit(12, c={}), [])
        with self.c:
            self.c.execute("UPDATE sessions SET ended_at=? WHERE session_id=?", (bus.now(), B))
            self.c.execute("UPDATE deliveries SET outcome=?", (f'not delivered: {B[:8]} is closed (--if-live: no resume)',))
        self.session(D, host=bus.SERVER_LABEL, tmux='task-new')
        self.assertEqual(bus.lane_take(self.c, 'leader', D)[0], 0)
        for m in (8, 9):
            self.watch(m, PERMISSION)
        self.assertEqual([self.limit(m, c={}) for m in (13, 14)], [[C], []])
        self.assertEqual([r['session_id'] for r in self.told()], [B, B, D, D])

    def test_an_empty_capture_is_not_the_end_of_a_stop(self):
        for m in (0, 6):
            self.watch(m, PERMISSION)
        self.watch(8, '')
        for m in (9, 15, 20):
            self.watch(m, PERMISSION)
        self.assertEqual(len(self.told()), 1)
        self.assertEqual(len(self.ring.rang), 1)

    def test_typing_the_notice_presses_no_key_on_a_limit_menu_of_the_leader(self):
        for m in (0, 6):
            self.watch(m, PERMISSION)
        calls = []
        with mock.patch.object(bus, 'place_alive', lambda *a: True), \
                mock.patch.object(bus, 'deliver_tmux', lambda *a, **k: 5), \
                mock.patch.object(bus, 'question_here', lambda *a, **k: ('', '')), \
                mock.patch.object(bus, 'cancel_exit_menu', lambda *a, **k: None), \
                mock.patch.object(bus, 'answer_limit_screen', lambda *a, **k: calls.append(a) or ''):
            d, = self.told()
            bus._delivery_try(self.c, dict(d))
            self.assertEqual(calls, [])
            bus._delivery_try(self.c, dict(d, ref='other'))         # the control: another message does look at the menu
            self.assertEqual(len(calls), 1)

    def test_the_laptop_pull_looks_for_model_limits(self):
        seen = []
        with mock.patch.object(bus, 'bus_role', lambda: 'client'), \
                mock.patch.object(bus, 'laptop_model_limits', lambda c: seen.append(1)), \
                mock.patch.object(bus, 'laptop_old_limit_sweep', lambda c: []), \
                mock.patch.object(bus, 'refused_restart_sweep', lambda *a: []), \
                mock.patch.object(bus, 'laptop_dialogs', lambda c: []):
            bus.pull(self.c)
        self.assertEqual(seen, [1])

    def test_no_state_file_or_an_odd_one_is_quiet(self):
        with mock.patch.object(bus, 'laptop_agents', self.no_key):
            self.assertEqual(bus.laptop_model_limits(self.c, self.NOW), [])
            for text in ('', '[]', '{"scoped": null}', '{"scoped": {"x": 1}}'):
                with open(self.acct, 'w') as fh:
                    fh.write(text)
                self.assertEqual(bus.laptop_model_limits(self.c, self.NOW), [], text)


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
