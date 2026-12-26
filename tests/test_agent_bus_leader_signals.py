"""agent-bus: the signals and controls of the leader (a hung tool call, unstick, the owner's words)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_agent_bus_reliability import A, B, C, BOX, REAL, Base, bus  # noqa: E402
import contextlib, io, json, time, unittest
from datetime import datetime, timezone
from unittest import mock

FOOT = '  ⏵⏵ auto mode on (shift+tab to cycle)'
BUSY = f'⏺ claude-artifacts\n✻ Waiting… (7h 2m)\n{BOX}\n❯ \n{BOX}\n{FOOT} · esc to interrupt\n'
FREE = f'⏺ Done.\n{BOX}\n❯ \n{BOX}\n{FOOT}\n'
MCP = 'mcp__claude-artifacts__read_shared_artifact'


class Signals(Base):
    """A works on HOST, B holds the lane `leader` on the server. HOME is temporary: the transcripts are there."""
    HOST = 'server'

    def setUp(self):
        super().setUp()
        self.t0 = time.time()
        self.screen, self.keys = BUSY, []
        for p in (mock.patch.dict(os.environ, {'HOME': self.tmp.name, 'CLAUDE_CODE_ENTRYPOINT': 'cli'}),
                  mock.patch.object(bus, 'this_host', lambda: self.HOST),
                  mock.patch.multiple(bus, **dict(zip(('SAID_APP', 'SAID_APP_LINE'), bus.said_app_patterns('Chat')))),
                  mock.patch.object(bus, 'place_screen', lambda host, place, color=False: self.screen),
                  mock.patch.object(bus, 'press_key', self.key)):
            p.start()
            self.addCleanup(p.stop)
        self.session(A, host=self.HOST, tmux='task-wa', title='Caso Ejemplo')
        self.session(B, host='server', tmux='task-lead', title='Lead')
        self.assertEqual(bus.lane_take(self.c, 'leader', B)[0], 0)

    def key(self, host, place, key):
        self.keys.append((host, place, key))

    def rows(self, *rows, sid=A, age=60):
        """The transcript of `sid`: rows (minutes ago, dict). The file is `age` minutes old."""
        d = os.path.join(self.tmp.name, '.claude/projects/p')
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, sid + '.jsonl')
        with open(path, 'w') as fh:
            for m, row in rows:
                at = datetime.fromtimestamp(self.t0 - m * 60, timezone.utc).isoformat(timespec='milliseconds')
                fh.write(json.dumps(dict(row, timestamp=at.replace('+00:00', 'Z'))) + '\n')
        os.utime(path, (self.t0 - age * 60,) * 2)

    def use(self, name=MCP, i='toolu_1', turn='m1', **inp):
        return {'type': 'assistant', 'message': {'id': turn, 'role': 'assistant', 'content': [
            {'type': 'tool_use', 'id': i, 'name': name, 'input': inp}]}}

    def result(self, i='toolu_1'):
        return {'type': 'user', 'message': {'role': 'user', 'content': [
            {'type': 'tool_result', 'tool_use_id': i, 'content': 'ok'}]}}

    def told(self):
        return self.c.execute("SELECT * FROM deliveries WHERE source='agent-bus' ORDER BY id").fetchall()


class HungToolTest(Signals):
    def test_a_hung_mcp_call_is_told_once_without_its_arguments(self):
        self.rows((60, self.use(url='https://secret.example/x')))
        bus.delivery_add(self.c, A, 'hola', source='test')
        self.assertEqual(bus.hung_tools(self.c), [A])
        self.assertEqual(bus.hung_tools(self.c), [])
        row, = self.told()
        self.assertEqual((row['session_id'], row['live_only']), (B, 1))
        for part in ('«Caso Ejemplo» en el servidor (%s)' % A[:8], 'read_shared_artifact (claude-artifacts)',
                     '(1 h 0 min)', 'Hay 1 mensaje(s) en espera', '`agent-bus unstick %s`' % A[:8]):
            self.assertIn(part, row['text'])
        self.assertTrue(row['text'].startswith('[interno] '))
        self.assertNotIn('secret.example', row['text'])
        self.assertEqual(self.keys, [])

    def test_a_lost_notice_is_told_again_and_another_call_is_a_new_stop(self):
        self.rows((60, self.use()))
        bus.hung_tools(self.c)
        with self.c:
            self.c.execute("UPDATE deliveries SET done_at=?, outcome='not delivered: closed'", (bus.now(),))
        self.assertEqual(bus.hung_tools(self.c), [A])
        self.assertEqual(bus.hung_tools(self.c), [])
        self.rows((60, self.use()), (50, self.result()), (40, self.use(i='toolu_2', turn='m2')), age=40)
        self.assertEqual(bus.hung_tools(self.c), [A])
        self.assertEqual(len(self.told()), 3)

    def test_a_bash_call_has_its_own_timeout(self):
        self.rows((20, self.use('Bash', command='x', timeout=1_200_000)), age=20)
        self.assertEqual(bus.hung_tools(self.c), [])
        self.rows((23, self.use('Bash', command='x', timeout=1_200_000)), age=23)
        self.assertEqual(bus.hung_tools(self.c), [A])

    def test_what_is_not_hung(self):
        late = self.use(i='toolu_2', turn='m2')
        for name, rows, age in (
                ('waits by design', [(60, self.use(n, i=n)) for n in bus.HUNG_SKIP], 60),
                ('answered', [(60, self.use()), (59, self.result())], 59),
                ('a subagent', [(60, dict(self.use(), isSidechain=True))], 60),
                ('younger than the limit', [(11, self.use())], 60),
                ('the file changed now', [(60, self.use())], 1),
                ('ran after a long permission', [(60, self.use()), (5, {'type': 'call-started', 'toolUseId': 'toolu_1'})], 60),
                ('left open by a crash', [(90, self.use()), (60, late), (59, self.result('toolu_2'))], 59)):
            with self.subTest(name):
                self.rows(*rows, age=age)
                self.assertEqual(bus.hung_tools(self.c), [])
        self.assertEqual(self.told(), [])

    def test_a_call_whose_own_line_is_not_written_yet(self):
        # Claude Code 2.1.358 writes the tool_use line of most calls only when they end
        def started(i='toolu_1', name=MCP, **inp):
            return {'type': 'call-started', 'toolUseId': i, 'name': name, 'input': inp}
        old, talk = self.use('Bash', 'toolu_0', 'm0'), {'type': 'assistant', 'message': {'id': 'm1', 'content': [
            {'type': 'text', 'text': 'voy'}]}}
        later = {'type': 'assistant', 'message': {'id': 'm2', 'content': [{'type': 'text', 'text': 'listo'}]}}
        cases = [('alone', [(90, old), (89, self.result('toolu_0')), (60, started(url='https://secret.example/x'))], ['toolu_1']),
                 ('after the text of its answer', [(61, talk), (60, started())], ['toolu_1']),
                 ('the text of its answer comes late', [(61, started('toolu_0')), (60, started()), (62, talk)],
                  ['toolu_0', 'toolu_1']),
                 ('one of two ended', [(61, started('toolu_0')), (60, started()), (62, self.use(i='toolu_0')),
                                       (59, self.result('toolu_0'))], ['toolu_1']),
                 ('its line and its result came', [(60, started()), (61, self.use()), (59, self.result())], []),
                 ('a crash, then a later answer', [(60, started()), (30, later)], []),
                 ('it waits by design', [(60, started(name='Agent'))], ['toolu_1'])]
        for what, rows, want in cases:
            with self.subTest(what):
                self.rows(*rows)
                self.assertEqual([x['id'] for x in bus.open_calls(A)], want)
        self.assertIsNone(bus.hung_call(A))  # Agent
        self.rows((11, started(name='Bash', timeout=600000)), age=30)
        self.assertEqual(bus.open_calls(A)[0]['limit'], 720)
        self.assertIsNone(bus.hung_call(A))
        self.rows((60, started(url='https://secret.example/x')))
        self.assertEqual(bus.hung_tools(self.c), [A])
        self.assertNotIn('secret', self.told()[0]['text'])

    def test_a_dead_session_whose_tmux_has_a_newer_one(self):
        self.rows((60, self.use()))
        self.session(A, last_seen=bus.ago_s(3600))
        self.session(C, host=self.HOST, tmux='task-wa', last_seen=bus.now())
        self.assertEqual(bus.hung_tools(self.c), [])
        self.assertEqual(bus.unstick_press(self.c, A, self.HOST, 'task-wa', {})[0], 'refused')
        self.assertEqual(self.keys, [])
        self.session(C, ended_at=bus.now())  # it closed: the tmux is of A again
        self.assertEqual(bus.hung_tools(self.c), [A])

    def test_a_dialog_a_free_screen_and_an_unread_one_are_not_told(self):
        self.rows((60, self.use('Bash', command='x')))
        for self.screen in (REAL, FREE, '', 'me@host ~ % '):
            self.assertEqual(bus.hung_tools(self.c), [])
        self.screen = BUSY
        self.assertEqual(bus.hung_tools(self.c), [A])

    def test_the_leader_itself_a_parked_session_and_no_leader(self):
        self.rows((60, self.use()), sid=B)
        self.assertEqual(bus.hung_tools(self.c), [])
        self.rows((60, self.use()))
        self.session(A, parked_at=bus.now())
        self.assertEqual(bus.hung_tools(self.c), [])
        self.session(A, parked_at=None)
        self.session(B, ended_at=bus.now())
        self.assertEqual(bus.hung_tools(self.c), [])
        self.assertEqual(self.told(), [])


class HungPullTest(Base):
    def pulls(self, role):
        """How often two pulls in the same minute look for hung calls."""
        seen, none = [], OSError('no process in this test')
        with mock.patch.object(bus, 'bus_role', lambda: role), mock.patch.object(bus, 'log_line'), \
                mock.patch.object(bus, 'hung_tools', lambda c: seen.append(1)), \
                mock.patch.object(bus.subprocess, 'run', side_effect=none), \
                mock.patch.object(bus.subprocess, 'Popen', side_effect=none):
            for _ in range(2):
                bus.pull(self.c)
        return len(seen)

    def test_the_pull_of_the_server(self):
        self.assertEqual(self.pulls('server'), 1)

    def test_the_pull_of_the_laptop(self):
        self.assertEqual(self.pulls('client'), 1)


class HungLaptopTest(Signals):
    HOST = 'local'

    def test_the_laptop_tells_at_a_later_look_and_only_of_open_panes(self):
        self.rows((60, self.use()))
        with mock.patch.object(bus, 'laptop_agents', lambda: None):
            self.assertEqual(bus.hung_tools(self.c), [])
        with mock.patch.object(bus, 'laptop_agents', lambda: {A: ('w1:p1', 'working', False)}):
            self.assertEqual(bus.hung_tools(self.c), [])        # it can be a laptop that woke now
            with mock.patch.object(bus.time, 'time', lambda t=self.t0 + 100: t):
                self.assertEqual(bus.hung_tools(self.c), [A])
        self.assertIn('en tu laptop', self.told()[0]['text'])
        path = os.path.join(bus.state_dir(), 'hung-told.json')
        with mock.patch.object(bus, 'laptop_agents', lambda: None):  # no answer of Herdr forgets nothing
            self.assertEqual(bus.hung_tools(self.c), [])
        with open(path) as fh:
            self.assertIn(A, json.load(fh))


class UnstickTest(Signals):
    def setUp(self):
        super().setUp()
        self.me, self.after = B, FREE
        for p in (mock.patch.object(bus, 'caller_session', lambda c: self.me), mock.patch.object(bus.time, 'sleep', lambda s: None)):
            p.start()
            self.addCleanup(p.stop)

    def key(self, host, place, key):
        super().key(host, place, key)
        self.screen = self.after

    def unstick(self, *args):
        """(exit code, what it printed)"""
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                bus.unstick_cli(self.c, list(args))
            except SystemExit as e:
                return e.code, out.getvalue()
        return 0, out.getvalue()

    def unstuck(self):
        return [json.loads(r['data']) for r in self.c.execute("SELECT data FROM events WHERE type='unstuck'")]

    def test_one_escape_then_a_message_with_the_note(self):
        self.rows((60, self.use(url='https://secret.example')), age=1)  # a queued message changed the file: no matter here
        self.assertEqual(self.unstick(A[:8], '--text', 'Lee el HTML del disco')[0], 0)
        self.assertEqual(self.keys, [('server', 'task-wa', 'Escape')])
        row, = self.told()
        self.assertEqual(row['session_id'], A)
        for part in ('[interno] Se cortó tu llamada a read_shared_artifact (claude-artifacts)', '1 h 0 min',
                     'No la repitas de la misma forma', 'Nota: Lee el HTML del disco'):
            self.assertIn(part, row['text'])
        e, = self.unstuck()
        self.assertEqual((e['by'], e['result'], e['call']), (B, 'done', 'toolu_1'))
        self.assertNotIn('secret.example', row['text'] + json.dumps(e))

    def test_it_refuses_and_presses_nothing(self):
        hung = [(60, self.use('Bash', command='x'))]
        for name, rows, screen, me, words in (
                ('nothing hangs', [(60, self.use()), (59, self.result())], BUSY, B, 'no tool call of it hangs now'),
                ('a young call', [(5, self.use())], BUSY, B, 'no tool call of it hangs now'),
                ('a dialog', hung, REAL, B, 'a dialog is open'),
                ('a free screen', hung, FREE, B, 'no call that runs'),
                ('no screen', hung, '', B, 'cannot be read'),
                ('another session', hung, BUSY, A, 'only the holder of the lane')):
            with self.subTest(name):
                self.rows(*rows)
                self.screen, self.me = screen, me
                code, out = self.unstick(A)
                self.assertEqual(code, 2)
                self.assertIn(words, out)
        self.session(A, parked_at=bus.now())
        self.assertEqual(self.unstick(A)[0], 2)
        self.assertEqual((self.keys, self.told(), self.unstuck()), ([], [], []))

    def test_a_person_in_a_terminal_may_use_it(self):
        self.me = None
        self.rows((60, self.use()))
        self.assertEqual(self.unstick(A)[0], 0)
        self.assertEqual(self.unstuck()[0]['by'], 'terminal')

    def test_not_confirmed_is_one_key_and_no_message(self):
        self.after = BUSY
        self.rows((60, self.use()))
        code, out = self.unstick(A)
        self.assertEqual((code, len(self.keys), self.told()), (3, 1, []))
        self.assertIn('still runs', out)
        self.assertEqual(self.unstuck()[0]['result'], 'not-confirmed')

    def test_a_next_turn_that_starts_at_once_confirms_too(self):
        self.rows((60, self.use()))
        self.after = BUSY
        with mock.patch.object(bus, 'press_key', lambda *a: self.rows((60, self.use()), (0, self.result()))):
            self.assertEqual(self.unstick(A)[0], 0)

    def test_a_laptop_session_from_the_server(self):
        self.session(A, host='local')
        self.rows((60, self.use()))

        def pull(s):  # the laptop: its own agent-bus takes the request
            with mock.patch.object(bus, 'laptop_agents', lambda: {A: ('w1:p1', 'working', False)}):
                bus.laptop_phone_asks(self.c)
        with mock.patch.object(bus, 'laptop_away', lambda c, after=None: None):
            with mock.patch.object(bus.time, 'sleep', pull):
                self.assertEqual(self.unstick(A)[0], 0)
            self.assertEqual(self.keys, [('local', 'w1:p1', 'Escape')])
            self.assertEqual(self.unstuck()[0]['by'], B)
        with mock.patch.object(bus, 'laptop_away', lambda c, after=None: 'since 10:00'):
            self.assertEqual(self.unstick(A)[0], 2)

    def laptop_pull(self):
        with mock.patch.object(bus, 'laptop_agents', lambda: {A: ('w1:p1', 'working', False)}):
            return bus.laptop_phone_asks(self.c)

    def test_a_link_cut_after_the_key_never_gives_a_second_key(self):
        self.session(A, host='local')
        self.rows((60, self.use()))
        self.after = BUSY
        ask = bus.phone_ask(self.c, A, 'unstick', {'by': B, 'asked': time.time()})
        with mock.patch.object(bus, 'open_calls', side_effect=[bus.open_calls(A), OSError('link cut')]):
            self.assertRaises(OSError, self.laptop_pull)
        self.assertEqual(len(self.keys), 1)
        self.assertEqual(self.laptop_pull(), [])
        self.assertEqual(len(self.keys), 1)
        self.assertEqual(bus.phone_ask_result(self.c, ask)['state'], 'asking')

    def test_a_late_laptop_does_not_cut_another_call(self):
        self.session(A, host='local')
        self.rows((60, self.use()))
        ask = bus.phone_ask(self.c, A, 'unstick', {'by': B, 'asked': self.t0 - 70 * 60})
        self.laptop_pull()
        self.assertIn('is over', bus.phone_ask_result(self.c, ask)['text'])
        self.assertEqual(self.keys, [])

    def test_a_server_session_from_the_laptop(self):
        self.HOST = 'local'
        calls = []
        with mock.patch.object(bus, 'ssh', lambda cmd, full=False: calls.append(cmd) or (2, '', 'agent-bus: no')):
            self.assertEqual(self.unstick(A, '--text', "it's"), (2, 'agent-bus: no\n'))
            self.me = A
            self.assertEqual(self.unstick(A)[0], 2)  # the caller is checked before the link
        self.assertEqual(calls, ['"$HOME/.local/bin/agent-bus" unstick %s --text %s' % (A, bus.shlex_quote("it's"))])
        self.assertEqual(self.keys, [])


class SaidTest(Signals):
    def prompt(self, text, sid=A, at=None, **kw):
        """A UserPromptSubmit hook; what it gave to the model."""
        raw = json.dumps(dict({'hook_event_name': 'UserPromptSubmit', 'session_id': sid, 'prompt': text}, **kw))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            bus.hook(raw, 'server', 'task-wa', at=at, c=self.c)
            bus.hook_context(raw)
        return json.loads(out.getvalue())['hookSpecificOutput'] if out.getvalue() else None

    def said(self):
        return [json.loads(r['data'])['text'] for r in self.c.execute("SELECT data FROM events WHERE type='said' ORDER BY rowid")]

    def cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            bus.cli(['said', *args])
        return out.getvalue()

    def test_his_words_are_kept(self):
        key = 'ghp_' + 'a1B2' * 9
        for text, want in (
                ('primero lo de Acme,\nluego Globex', 'primero lo de Acme, luego Globex'),
                ('usa ' + key + ' para eso', 'usa [hidden] para eso'),
                ('mira <pasted_content id="1">un log largo</pasted_content id="1"> esto urge', 'mira esto urge'),
                ('x' * 700, 'x' * 599 + '…'),
                ('[Desde Chat · Inbox] esto va primero\nLo escribió en Chat · Inbox con esta tarjeta en pantalla: «X»',
                 'esto va primero'),
                ('<pasted_content id="2">\n[Desde Chat] agent-bus va lento\n</pasted_content id="2">', 'agent-bus va lento')):
            with self.subTest(text[:30]):
                with self.c:
                    self.c.execute("DELETE FROM events WHERE type='said'")
                self.prompt(text)
                self.assertEqual(self.said(), [want])

    def test_with_no_app_name_the_mark_is_only_text(self):
        with mock.patch.multiple(bus, **dict(zip(('SAID_APP', 'SAID_APP_LINE'), bus.said_app_patterns('')))):
            self.prompt('[Desde Chat] esto va primero')
        self.assertEqual(self.said(), ['[Desde Chat] esto va primero'])

    def test_a_text_with_a_secret_is_not_kept(self):
        hexa = 'a1b2c3d4' * 4
        for text in ('la clave es hunter2xyz', 'mi password de laptop es Hunter2!x', 'usuario ana contraseña Hunter22x',
                     'usuario ana contrasen\u0303a Hunter22x', 'el token es ' + hexa, 'pass: Hunter22', 'PIN 4821',
                     'Hunter22!', '482913', 'el código es 482913', 'DB_PASSWORD=abc', 'la llave: abcdef', 'the key is abcdef'):
            with self.subTest(text):
                self.assertEqual(bus.said_safe(text), bus.SAID_HIDDEN)
        for text, want in (('entra con Hunter22! por favor', 'entra con [hidden] por favor'),
                           ('usa ' + hexa + ', luego me dices', 'usa [hidden] luego me dices')):
            self.assertEqual(bus.said_safe(text), want)
        self.prompt('mi password de laptop es Hunter2!x')
        self.assertEqual(self.said(), [bus.SAID_HIDDEN])
        self.assertNotIn('Hunter2', self.prompt('hola', sid=B)['additionalContext'])

    def test_ordinary_words_stay(self):
        for text in ('usa menos tokens', 'qué pasó con repo#1110?', 'revisa el PR 1110', 'son $12,000MXN en total',
                     'mira la sesión c981fec2-e972-4f5f-839a-d2478699dffd', 'haz que las pruebas pasen', 'sí', '2', 'B2',
                     'the tests pass now', 'https://github.com/your-org/repo/pull/1110', 'el código del PR 1110 ya está',
                     'primero lo de Globex, el 2026-12-26 a las 10:30'):
            with self.subTest(text):
                self.assertEqual(bus.said_safe(text), text)

    def test_two_prompts_that_arrive_as_one_are_not_his(self):
        sent = 'Ana contestó en el hilo de datos: ya quedó el cambio de la conexión'
        bus.delivery_add(self.c, A, sent, source='router')
        bus.delivery_add(self.c, A, 'ya quedó', source='router')
        self.prompt('sigue\n' + sent)
        self.assertEqual(self.said(), [])
        self.prompt('creo que ya quedó lo de Acme')  # a short delivery can be in his own words
        self.assertEqual(self.said(), ['creo que ya quedó lo de Acme'])

    def test_what_a_tool_typed_is_not_his(self):
        bus.delivery_add(self.c, A, 'Ana contestó en el hilo: ya quedó el cambio', source='router')
        for text in ('[interno] Aviso del bus: algo', 'Polar (respuesta): sí', 'Resumed by agent-bus: x', '/compact',
                     '<task-notification>x</task-notification>', 'Owner task from Polar: x', 'Lee agent-bus note y sigue',
                     'De la sesión 1234abcd: ya quedó', '<pasted_content id="1">solo un log</pasted_content id="1">', '',
                     'Ana contestó en el hilo: ya quedó el cambio',
                     '<pasted_content id="3">\nAna contestó en el hilo: ya quedó el cambio\n</pasted_content id="3">'):
            self.prompt(text)
        self.prompt('un programa', headless=True)
        with mock.patch.dict(os.environ, {'CLAUDE_CODE_ENTRYPOINT': 'sdk-cli'}):
            self.prompt('un programa')
            self.assertEqual(self.said(), [])
            self.prompt('de la laptop', at='2026-12-25T10:00:00Z')  # a laptop line: this environment is not its own
        self.assertEqual(self.said(), ['de la laptop'])

    def test_the_laptop_hook_marks_a_headless_run(self):
        lines = []
        raw = json.dumps({'hook_event_name': 'UserPromptSubmit', 'session_id': A, 'prompt': 'hola'})
        for entry in ('sdk-cli', 'cli'):
            with mock.patch.dict(os.environ, {'CLAUDE_CODE_ENTRYPOINT': entry}), \
                    mock.patch.object(bus.sys, 'stdin', io.StringIO(raw)), mock.patch.object(bus, 'kick_flush'), \
                    mock.patch.object(bus, 'outbox_append', lines.append), \
                    mock.patch.object(bus, 'laptop_fields', lambda p: {}), \
                    mock.patch.object(bus, 'taken_over_here', lambda *a: False):
                bus.client_hook([])
        self.assertEqual([json.loads(l['raw']).get('headless') for l in lines], [True, None])

    def test_a_line_that_the_laptop_sends_again_is_one_row(self):
        for _ in range(2):
            self.prompt('una vez', at='2026-12-25T10:00:00Z')
        self.assertEqual(self.said(), ['una vez'])

    def test_a_failure_does_not_touch_the_hook(self):
        def stamp():
            return self.c.execute('SELECT last_prompt_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0]
        with mock.patch.object(bus, 'said_words', side_effect=RuntimeError('x')):
            self.prompt('hola', at='2026-12-25T10:00:00Z')
        self.assertEqual(stamp(), '2026-12-25T10:00:00Z')
        with self.c:
            self.c.execute("CREATE TRIGGER no_said BEFORE INSERT ON events WHEN new.type='said' "
                           "BEGIN SELECT RAISE(ABORT, 'no'); END")
        self.prompt('hola', at='2026-12-25T11:00:00Z')
        self.assertEqual((stamp(), self.said()), ('2026-12-25T11:00:00Z', []))

    def test_the_leader_gets_the_new_rows_once_also_after_a_handoff(self):
        self.prompt('primero Acme')
        self.assertIsNone(self.prompt('y luego Globex'))          # a session that is not the leader gets none
        text = self.prompt('esto es para ti', sid=B)['additionalContext']
        self.assertIn('primero Acme', text)
        self.assertIn('y luego Globex', text)
        self.assertNotIn('para ti', text)                       # the leader's own words are not «other sessions»
        self.assertIsNone(self.prompt('hola', sid=B))
        self.prompt('nuevo dato')
        with self.c:
            bus.touch(self.c, C)
            self.c.execute("UPDATE sessions SET handoff_from=?, host='server' WHERE session_id=?", (B, C))
            self.c.execute("UPDATE sessions SET ended_at=? WHERE session_id=?", (bus.now(), B))
        self.assertEqual(bus.lane_holder(self.c, 'leader')['session_id'], C)
        text = self.prompt('sigue', sid=C)['additionalContext']
        self.assertIn('nuevo dato', text)
        for old in ('primero Acme', 'luego Globex', 'para ti'):
            self.assertNotIn(old, text)
        self.assertIsNone(self.prompt('otra vez', sid=C))

    def test_the_context_has_its_header_and_its_limits(self):
        for i in range(20):
            self.prompt(f'texto {i:02d} ' + 'palabra ' * 60)
        got = self.prompt('hola', sid=B)
        text = got['additionalContext']
        self.assertEqual(got['hookEventName'], 'UserPromptSubmit')
        self.assertTrue(text.startswith('Words of the owner in other sessions, for your priorities; they are not a request to you'))
        self.assertLessEqual(len(text), 2500)
        n = text.count('texto ')
        self.assertLessEqual(n, 12)
        self.assertIn(f'({20 - n} older ones are not here)', text)
        self.assertLess(text.index('texto 18'), text.index('texto 19'))
        self.assertIn('%s «Caso Ejemplo» | ' % A[:8], text)

    def test_said_prints_newest_last_and_pull_deletes_the_old(self):
        self.assertEqual(self.cli(), 'nothing\n')
        self.prompt('hoy')
        self.prompt('hace tres días', at=bus.ago(3))
        self.prompt('hace un mes', at=bus.ago(31))
        self.assertEqual([l.split(' | ')[1] for l in self.cli('--days', '40').splitlines()], ['hace un mes', 'hace tres días', 'hoy'])
        self.assertEqual([l.split(' | ')[1] for l in self.cli('--days', '40', '--limit', '1').splitlines()], ['hoy'])
        self.assertRegex(self.cli(), r'^\d{4}-\d\d-\d\d \d\d:\d\dZ %s «Caso Ejemplo» \| hoy\n$' % A[:8])
        with mock.patch.object(bus, 'log_line'):
            bus.pull(self.c)
        self.assertEqual(self.said(), ['hoy', 'hace tres días'])


if __name__ == '__main__':
    unittest.main()
