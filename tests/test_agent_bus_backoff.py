"""agent-bus: startup menus (Chrome, Settings Error), the back-off of a row that does not go in, stuck_sweep for a
parked session (2026-12-03 incident: two parked server sessions with about 5000 failed tries each)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402
import importlib.machinery, importlib.util, json, tempfile, unittest
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / 'bin/agent-bus'
loader = importlib.machinery.SourceFileLoader('agent_bus_backoff', str(PATH))
spec = importlib.util.spec_from_loader('agent_bus_backoff', loader)
bus = importlib.util.module_from_spec(spec)
loader.exec_module(bus)

A = 'a' * 8 + '-0000-0000-0000-' + '0' * 12


def chrome(cursor_on):
    keep = '❯ 1. No, keep browser tools off' if cursor_on == 'keep' else '  1. No, keep browser tools off'
    use = '❯ 2. Yes, use my browser' if cursor_on == 'use' else '  2. Yes, use my browser'
    return f"\n Claude in Chrome extension detected\n\n {keep}\n {use}\n\n Enter to confirm · Esc to cancel\n"


SETTINGS = ("\n Settings Error\n\n ~/.claude/settings.json\n Invalid or malformed JSON\n"
            " Files with errors are skipped entirely\n\n ❯ 1. Fix with Claude\n  2. Exit and fix manually\n"
            "  3. Continue without these settings\n")
BOX = "\n" + "─" * 20 + "\n❯ \n" + "─" * 20 + "\n"


# The real «Claude in Chrome» start screen of 2026-12-03 on server (tmux capture-pane), cursor on «No».
REAL_CHROME = (" ▐▛███▜▌   Claude Code v2.1\n▝▜█████▛▘  Fable 5 · Claude Max\n  ▘▘ ▝▝    ~/work\n\n"
               "──────────────────────────────────────────────\n Claude in Chrome extension detected\n\n"
               " ❯ 1. No, keep browser tools off\n   2. Yes, use my browser\n\n Enter to confirm · Esc to cancel\n\n\n")
PERMISSION = ("\n Bash command\n\n   rm -rf build\n\n Do you want to proceed?\n ❯ 1. Yes\n   2. Yes, and don't ask "
              "again for rm commands\n   3. No, and tell Claude what to do differently (esc)\n\n Esc to cancel\n")


class MenuTest(unittest.TestCase):
    def setUp(self):
        self.keys, self.screens = [], []
        self.saved = {k: getattr(bus, k) for k in ('press_key', 'place_screen')}
        bus.press_key = lambda host, place, key: self.keys.append(key) or True
        # the second capture, just before the key: the next screen of the list, else the screen given to the call
        bus.place_screen = lambda host, place: self.screens.pop(0) if self.screens else self.out

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(bus, k, v)

    def answer(self, out, *later):
        self.out, self.screens = out, list(later)
        return bus.answer_limit_screen('server', 'p', out)

    def test_chrome_cursor(self):
        self.assertEqual(bus.chrome_menu_cursor(chrome('keep')), bus.CHROME_KEEP_OFF)
        self.assertEqual(bus.chrome_menu_cursor(chrome('use')), bus.CHROME_USE_BROWSER)
        self.assertEqual(bus.chrome_menu_cursor(REAL_CHROME), bus.CHROME_KEEP_OFF)
        self.assertIsNone(bus.chrome_menu_cursor(chrome('keep') + BOX))
        self.assertIsNone(bus.chrome_menu_cursor('nothing'))

    def test_real_capture_gets_enter_exactly_once(self):
        self.assertEqual(self.answer(REAL_CHROME), 'chrome')
        self.assertEqual(self.keys, ['Enter'])

    def test_quoted_menu_above_a_permission_prompt_gets_no_key(self):
        self.assertEqual(self.answer(chrome('keep') + PERMISSION), '')
        self.assertEqual(self.keys, [])

    def test_extra_line_below_the_menu_gets_no_key(self):
        self.assertEqual(self.answer(chrome('keep') + ' something else\n'), '')
        self.assertEqual(self.keys, [])

    def test_third_option_row_gets_no_key(self):
        out = chrome('keep').replace(' Enter to confirm', '   3. Yes, always\n Enter to confirm')
        self.assertEqual(self.answer(out), '')
        self.assertEqual(self.keys, [])

    def test_title_inside_a_longer_line_gets_no_key(self):
        out = chrome('keep').replace(' Claude in Chrome extension detected', ' Note: Claude in Chrome extension detected here')
        self.assertEqual(self.answer(out), '')
        self.assertEqual(self.keys, [])

    def test_cursor_on_yes_gets_no_key(self):
        self.assertEqual(self.answer(chrome('use')), '')
        self.assertEqual(self.keys, [])

    def test_second_capture_that_differs_gets_no_key(self):
        for later in (chrome('use'), PERMISSION, chrome('keep') + PERMISSION, ''):
            self.keys.clear()
            self.assertEqual(self.answer(chrome('keep'), later), '', later)
            self.assertEqual(self.keys, [], later)

    def test_settings_error_is_blocking(self):
        self.assertTrue(bus.settings_error_menu(SETTINGS))
        self.assertFalse(bus.settings_error_menu(SETTINGS + BOX))
        self.assertIsNone(bus.question_kind(SETTINGS))  # question_kind keeps the results of main
        self.assertEqual(bus.start_screen_kind(SETTINGS), 'settings')
        self.assertEqual(self.answer(SETTINGS), '')
        self.assertEqual(self.keys, [])
        self.assertEqual(bus.menu_reason(SETTINGS)[0], 'settings')

    def test_menu_reason_unknown_and_chrome(self):
        self.assertEqual(bus.menu_reason(chrome('use'))[0], 'chrome')
        self.assertIn('no está en «No»', bus.menu_reason(chrome('use'))[1])
        self.assertIn('presiona Enter', bus.menu_reason(chrome('keep'))[1])
        self.assertEqual(bus.menu_reason('Some menu\n1. a\n2. b')[0], 'nobox')
        self.assertEqual(bus.menu_reason(BOX), ('', ''))


class BackoffTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ['AGENT_BUS_DB'] = os.path.join(self.tmp.name, 'bus.db')
        os.environ['AGENT_BUS_STATE_DIR'] = self.tmp.name
        self.c = bus.connect()
        self.saved = {k: getattr(bus, k) for k in ('place_screen', 'harness_alarm')}
        self.screen, self.alarms = 'Some menu\n1. a\n2. b', []
        bus.place_screen = lambda host, place: self.screen
        bus.harness_alarm = lambda *a, **k: self.alarms.append(a)
        with self.c:
            bus.touch(self.c, A)
            self.c.execute("UPDATE sessions SET host='server', tmux='task-wa' WHERE session_id=?", (A,))
            self.c.execute("INSERT INTO deliveries(session_id, host, text, ref, created_at, tries, place) "
                           "VALUES(?,?,?,?,?,?,?)", (A, 'server', 'hi', 'hi', bus.now(), 5, 'task-wa'))

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(bus, k, v)
        self.c.close()
        self.tmp.cleanup()

    def row(self, tries=5):
        d = self.c.execute('SELECT * FROM deliveries').fetchone()
        return d

    def test_free_tries_have_no_wait(self):
        with self.c:
            self.c.execute('UPDATE deliveries SET tries=1')
        self.assertFalse(bus.delivery_backoff_skip(self.c, self.row()))

    def test_steps_then_stop_with_one_alarm(self):
        d, t, waits = self.row(), 1000.0, []
        for step in bus.DELIVERY_BACKOFF:  # five failures: wait 1, 2, 5, 15, 30 min after each
            bus.delivery_backoff_note(self.c, d, False, t)
            self.assertTrue(bus.delivery_backoff_skip(self.c, d, t + step - 1))
            self.assertFalse(bus.delivery_backoff_skip(self.c, d, t + step + 1))
            waits.append(step)
            t += step + 1
        self.assertEqual(waits, [60, 120, 300, 900, 1800])
        self.assertEqual(self.alarms, [])
        bus.delivery_backoff_note(self.c, d, False, t)  # the sixth failure stops the row
        self.assertEqual(len(self.alarms), 1)
        ev = self.c.execute("SELECT data FROM events WHERE type='delivery-stopped'").fetchall()
        self.assertEqual(len(ev), 1)
        self.assertIn('nobox', ev[0]['data'])
        self.assertIn('Some menu', ev[0]['data'])
        self.assertTrue(bus.delivery_backoff_skip(self.c, d, t + 10 ** 6))  # pane unchanged: stays stopped
        self.screen = BOX  # pane changed: new tries
        self.assertFalse(bus.delivery_backoff_skip(self.c, d, t + 10 ** 6))
        self.assertEqual(len(self.alarms), 1)

    def test_settings_error_stops_at_once(self):
        self.screen = SETTINGS
        d = self.row()
        bus.delivery_backoff_note(self.c, d, False, 1000.0)
        self.assertEqual(len(self.alarms), 1)
        self.assertTrue(bus.delivery_backoff_skip(self.c, d, 1000.0 + 10 ** 6))
        ev = self.c.execute("SELECT data FROM events WHERE type='delivery-stopped'").fetchone()
        self.assertEqual(json.loads(ev['data'])['code'], 'settings')

    def test_first_delivery_is_never_skipped(self):
        d = self.row()
        for n in range(5):
            bus.delivery_backoff_note(self.c, d, False, 1000.0 + n)
        for tries in range(bus.DELIVERY_FREE_TRIES):
            with self.c:
                self.c.execute('UPDATE deliveries SET tries=?', (tries,))
            self.assertFalse(bus.delivery_backoff_skip(self.c, self.row(), 1001.0), tries)

    def test_row_with_no_place_keeps_stepping_and_never_stops(self):
        with self.c:
            self.c.execute("UPDATE deliveries SET place=NULL")
            self.c.execute("UPDATE sessions SET tmux=NULL")
        d, t = self.row(), 1000.0
        for _ in range(len(bus.DELIVERY_BACKOFF) + 4):
            bus.delivery_backoff_note(self.c, d, False, t)
            self.assertTrue(bus.delivery_backoff_skip(self.c, d, t + 10))
            t += bus.DELIVERY_BACKOFF[-1] + 1
            self.assertFalse(bus.delivery_backoff_skip(self.c, d, t))  # the last wait is over: a new try
        self.assertEqual(self.alarms, [])
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='delivery-stopped'").fetchone()[0], 0)

    def test_lease_conflict_is_not_a_failure(self):
        d = self.row()
        for _ in range(10):
            bus.delivery_backoff_note(self.c, d, False, 1000.0, line='queued 5: ' + bus.LEASE_BUSY)
        self.assertFalse(bus.delivery_backoff_skip(self.c, d, 1001.0))

    def bo(self, st=None):
        path = os.path.join(self.tmp.name, 'delivery-backoff.json')
        if st is not None:
            Path(path).write_text(json.dumps(st))
        return json.loads(Path(path).read_text())

    def test_prune_drops_rows_that_are_no_longer_open(self):
        d = self.row()
        bus.delivery_backoff_note(self.c, d, False, 1000.0)
        st = self.bo()
        st['99999'] = {'n': 1, 'at': 1.0}
        self.bo(st)
        bus.delivery_backoff_prune(self.c)
        self.assertEqual(set(self.bo()), {str(d['id'])})
        with self.c:
            self.c.execute('UPDATE deliveries SET done_at=?', (bus.now(),))
        bus.delivery_backoff_prune(self.c)
        self.assertEqual(self.bo(), {})
        self.assertEqual([f for f in os.listdir(self.tmp.name) if '.tmp' in f or f.startswith('.delivery')], [])

    def test_done_row_is_forgotten(self):
        d = self.row()
        bus.delivery_backoff_note(self.c, d, False, 1000.0)
        self.assertTrue(bus.delivery_backoff_skip(self.c, d, 1001.0))
        bus.delivery_backoff_note(self.c, d, True, 1002.0)
        self.assertFalse(bus.delivery_backoff_skip(self.c, d, 1003.0))


class ParkedSweepTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ['AGENT_BUS_DB'] = os.path.join(self.tmp.name, 'bus.db')
        os.environ['AGENT_BUS_STATE_DIR'] = self.tmp.name
        self.c = bus.connect()
        self.saved = {k: getattr(bus, k) for k in ('place_screen', 'stuck_send_card', 'place_alive')}
        self.cards, self.alive = [], True
        bus.place_screen = lambda host, place: 'Pick one\n❯ 1. a\n  2. b\nEnter to confirm'
        bus.stuck_send_card = lambda t, ctx, body: self.cards.append(t) or 'card1'
        bus.place_alive = lambda host, place: self.alive
        with self.c:
            bus.touch(self.c, A)
            self.c.execute("UPDATE sessions SET host='server', tmux='task-wa', parked_at=? WHERE session_id=?",
                           (bus.now(), A))

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(bus, k, v)
        self.c.close()
        self.tmp.cleanup()

    def add(self, mins):
        with self.c:
            self.c.execute("INSERT INTO deliveries(session_id, host, text, ref, created_at, tries, place) "
                           "VALUES(?,?,?,?,?,?,?)", (A, 'server', 'hi', 'hi', bus.ago_s(mins * 60), 9, 'task-wa'))

    def test_parked_with_live_tmux_and_old_row_gets_a_card(self):
        self.add(bus.DELIVERY_ALARM_MIN + 5)
        self.assertEqual(bus.stuck_sweep(self.c), [A])
        self.assertEqual(len(self.cards), 1)

    def test_parked_with_dead_tmux_or_young_row_gets_none(self):
        self.add(bus.DELIVERY_ALARM_MIN + 5)
        self.alive = False
        self.assertEqual(bus.stuck_sweep(self.c), [])
        self.alive = True
        with self.c:
            self.c.execute('UPDATE deliveries SET created_at=?', (bus.ago_s(bus.STUCK_MIN * 60 + 60),))
        if bus.DELIVERY_ALARM_MIN > bus.STUCK_MIN + 1:
            self.assertEqual(bus.stuck_sweep(self.c), [])


if __name__ == '__main__':
    unittest.main()
