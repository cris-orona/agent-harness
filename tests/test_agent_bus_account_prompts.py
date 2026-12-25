"""agent-bus: Claude Code 2.1.337 prompts. The «another account» dialog, and the scan for a session that sits idle
at the usage limit of an old login (old_limit_view, old_limit_sweep)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import contextlib, io, json, unittest
from unittest import mock
import test_agent_bus as T

bus, A = T.bus, T.A

DIALOG = """  This session belongs to another account

  Started as    alice@example.com
  Logged in as  bob@example.org

  ❯ Exit Claude Code
    Change login
    Copy to bob@example.org and continue
    Continue, and don't ask again for alice@example.com → bob@example.org


  Enter to confirm · Esc to exit
"""
RULE = '─' * 60
LIMIT_LINE = """  ⎿  You've hit your weekly limit · resets Dec 9 at 10pm (Europe/Berlin)
     /usage-credits to finish what you're working on.
"""
STATUS = "  alpha ⚠ semana 100 % → 9-dic 22:00 · Fable 73 %\n  ⏵⏵ auto mode on (shift+tab to cycle)\n"
IDLE = f"{LIMIT_LINE}\n{RULE}\n❯ \n{RULE}\n{STATUS}"
MENU = """  ⎿  You've hit your weekly limit · resets Dec 9 at 10pm (Europe/Berlin)
     /usage-credits to finish what you're working on.

 What do you want to do?

 ❯ 1. Stop and wait for limit to reset
   2. Wait here, then continue automatically at Dec 9 at 10pm
   3. Switch to usage credits

 Enter to confirm · Esc to cancel
"""


class AccountMoveDialogTest(T.DeliverBase):
    PATCHED = T.DeliverBase.PATCHED + ('place_screen', 'press_key', 'deliver')

    def test_detects_the_dialog_with_both_accounts(self):
        self.assertEqual(bus.account_move_dialog(DIALOG),
                         ('alice@example.com', 'bob@example.org'))
        self.assertEqual(bus.question_kind(DIALOG), 'account')
        self.assertEqual(bus.start_screen_kind(DIALOG), 'account')

    def test_a_quote_above_an_input_box_is_not_the_dialog(self):
        quoted = DIALOG + f"\n{RULE}\n❯ \n{RULE}\n  ⏵⏵ auto mode on\n"
        self.assertIsNone(bus.account_move_dialog(quoted))
        self.assertIsNone(bus.account_move_dialog(DIALOG.replace('Esc to exit', 'Esc to cancel')))
        self.assertIsNone(bus.account_move_dialog(DIALOG.replace('This session belongs to another account', 'Other')))
        self.assertIsNone(bus.account_move_dialog(DIALOG.replace('Exit Claude Code', 'Quit')))
        self.assertIsNone(bus.account_move_dialog(''))
        self.assertIsNone(bus.account_move_dialog(None))
        self.assertIsNone(bus.account_move_dialog(T.LIMIT_MENU))

    def test_claude_ready_is_false_for_the_dialog(self):
        self.assertFalse(bus.claude_ready(DIALOG))
        self.assertTrue(bus.claude_ready(IDLE))

    def test_wake_remote_types_nothing_and_reports_the_kind(self):
        self.set_session(host='server', tmux='task-waaaaaaaa')
        told = []
        bus.place_screen = lambda host, place: DIALOG
        keys = []
        bus.press_key = lambda host, place, key: keys.append(key) or True
        row = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (A,)).fetchone()
        with mock.patch.object(bus, 'tell_account_move',
                               lambda c, sid, about, accounts, place=None: told.append((accounts, place)) or 'new'), \
                mock.patch.object(bus, 'show_server_place', lambda *a, **k: None), \
                mock.patch.object(bus, 'wake_no_box_note', lambda *a, **k: None), \
                mock.patch.object(bus, 'server_start_dir', lambda cwd, branch: ('/tmp', '')), \
                mock.patch.object(bus, 'resume_flag', lambda c, sid: ''):
            ok, msg = self.saved['wake_remote'](self.c, A, row, [{'about': 'demo'}], ready_timeout=5, poll=0)
        self.assertFalse(ok)
        self.assertIn('another account', msg)
        self.assertEqual(self.tmux_calls, [])  # no text typed
        self.assertEqual(keys, [])
        self.assertEqual(told[0][0][0], 'alice@example.com')

    def test_delivery_is_queued_and_the_card_goes_out_once(self):
        self.set_session(host='server', tmux='task-wa')
        bus.place_screen = lambda host, place: DIALOG
        keys = []
        bus.press_key = lambda host, place, key: keys.append(key) or True
        cards = []
        saved = bus.polar_wake_card
        bus.polar_wake_card = lambda title, ctx, plain, body=None, options=None: cards.append(body) or 'card1'
        try:
            self.rc_tmux = 5
            out = self.saved['deliver'](self.c, A, 'hello')
            out2 = self.saved['deliver'](self.c, A, 'again')
        finally:
            bus.polar_wake_card = saved
        self.assertTrue(out.startswith('queued'), out)
        self.assertIn('another account', out)
        self.assertIn('another account', out2)
        self.assertEqual(keys, [])
        self.assertEqual(len(cards), 1)
        self.assertIn('claude-account approve-moves', cards[0])
        self.assertIn('alice@example.com', cards[0])


class OldLimitViewTest(unittest.TestCase):
    def test_menu(self):
        self.assertEqual(bus.old_limit_view(MENU), 'menu')

    def test_idle(self):
        self.assertEqual(bus.old_limit_view(IDLE), 'idle')
        self.assertEqual(bus.old_limit_view(T.LIMIT_MENU_GONE), 'idle')

    def test_a_running_turn_is_not_idle(self):
        self.assertIsNone(bus.old_limit_view(IDLE.replace('⏵⏵ auto mode on (shift+tab to cycle)',
                                                          'esc to interrupt')))

    def test_limit_line_in_scrollback_is_not_idle(self):
        later = f"{LIMIT_LINE}\n⏺ I will check the build now.\n\n{RULE}\n❯ \n{RULE}\n{STATUS}"
        self.assertIsNone(bus.old_limit_view(later))

    def test_a_draft_in_the_box_is_not_idle(self):
        self.assertIsNone(bus.old_limit_view(IDLE.replace('❯ \n', '❯ hello\n')))

    def test_a_permission_prompt_is_not_idle(self):
        perm = f"{LIMIT_LINE}\n Bash command\n\n   rm -rf build\n\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n\n Esc to cancel\n"
        self.assertIsNone(bus.old_limit_view(perm))
        self.assertIsNone(bus.old_limit_view(T.BG_PERMISSION))

    def test_the_model_limit_menu_is_not_ours(self):
        model = """  You've reached your Fable limit · resets Dec 9

  ❯ Switch to Opus 5.5 and continue
    Continue with Fable 5.2

  Enter to confirm · Esc to cancel
"""
        self.assertIsNone(bus.old_limit_view(model))
        self.assertIsNone(bus.old_limit_view(''))
        self.assertIsNone(bus.old_limit_view(None))

    def test_the_status_line_account(self):
        self.assertEqual(bus.old_limit_status_account(IDLE), 'alpha')
        self.assertEqual(bus.old_limit_status_account(MENU), '')


class OldLimitSweepTest(T.DeliverBase):
    PATCHED = T.DeliverBase.PATCHED + ('place_screen', 'press_key', 'account_switch', 'account_state')

    def setUp(self):
        super().setUp()
        self.keys = []
        self.screens = {'task-wa': IDLE}
        self.listed = ['task-wa']
        self.switch = [bus.ago_s(3600), True]
        self.state = {'current': 'beta'}

        def ssh(cmd, timeout=40):
            self.ssh_calls.append(cmd)
            if 'list-sessions' in cmd:
                return 0, '\n'.join(self.listed)
            return 1, ''  # no tmux left (the restart path)
        bus.ssh = ssh
        bus.place_screen = lambda host, place: self.screens.get(place, '')
        bus.press_key = lambda host, place, key: self.keys.append(key) or True
        bus.account_switch = lambda: tuple(self.switch)
        bus.account_state = lambda: self.state
        self.set_session(host='server', tmux='task-wa', started_at=bus.ago_s(7200), last_seen=bus.ago_s(3000))

    def refused(self):
        return [json.loads(r['data']) for r in self.c.execute("SELECT data FROM events WHERE type='refused'")]

    def add_event(self, typ, data, at=None):
        with self.c:
            self.c.execute('INSERT INTO events VALUES(?,?,?,?)', (at or bus.now(), A, typ, json.dumps(data)))

    def test_idle_old_login_gets_one_refused_event(self):
        bus.old_limit_sweep(self.c)
        self.assertEqual(self.refused(), [{'error': 'old_account_limit', 'tmux': 'task-wa', 'source': 'scan'}])
        self.assertEqual(bus.refused_error({'refused_data': json.dumps(self.refused()[0])}), 'old_account_limit')
        bus.old_limit_sweep(self.c)  # a second pull: no second event
        self.assertEqual(len(self.refused()), 1)
        self.assertEqual(self.keys, [])
        self.assertEqual(len(self.ssh_calls), 2)  # one ssh call for each pull, none for each session

    def test_the_restart_sweep_acts_on_the_event(self):
        bus.old_limit_sweep(self.c)
        bus.refused_restart_sweep(self.c)
        self.assertEqual(self.tmux_calls, [('task-wa', '/exit')])
        self.assertEqual(len(self.events('refused-exit')), 1)

    def events(self, typ):
        return [json.loads(r['data']) for r in self.c.execute('SELECT data FROM events WHERE type=?', (typ,))]

    def test_no_event_when_the_process_started_after_the_switch(self):
        self.set_session(started_at=bus.ago_s(600))
        bus.old_limit_sweep(self.c)
        self.assertEqual(self.refused(), [])
        self.add_event('start', {'source': 'resume'}, at=bus.ago_s(300))  # a resume after the switch
        self.set_session(started_at=bus.ago_s(7200))
        bus.old_limit_sweep(self.c)
        self.assertEqual(self.refused(), [])

    def test_a_clear_after_the_switch_is_not_a_process_start(self):
        # 2026-12-23: a /clear 51 s after the switch gave the process a new id, and the bus did not restart it.
        old = '99999999-9999-4999-8999-999999999999'
        with self.c:
            self.c.execute('INSERT INTO sessions(session_id, host, started_at, ended_at) SELECT ?, host, ?, ? FROM sessions '
                           'WHERE session_id=?', (old, bus.ago_s(9000), bus.ago_s(600), A))
        self.set_session(started_at=bus.ago_s(600))
        self.add_event('cleared-from', {'from': old}, at=bus.ago_s(600))
        self.add_event('refused', {'error': 'old_account_limit', 'tmux': 'task-wa'}, at=bus.ago_s(100))
        bus.refused_restart_sweep(self.c)
        self.assertEqual(self.tmux_calls, [('task-wa', '/exit')])
        self.add_event('start', {'source': 'resume'}, at=bus.ago_s(50))   # a real start after the /clear counts
        s = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (A,)).fetchone()
        self.assertEqual(bus.last_start(self.c, A, s), max(bus.ago_s(50), s['started_at']))

    def test_no_event_when_the_live_account_is_blocked_or_no_switch(self):
        self.switch = [bus.ago_s(3600), False]
        bus.old_limit_sweep(self.c)
        self.switch = [None, True]
        bus.old_limit_sweep(self.c)
        self.assertEqual(self.refused(), [])
        self.assertEqual(self.ssh_calls, [])

    def test_no_event_when_a_newer_refused_event_exists(self):
        self.add_event('refused', {'error': 'old_account_limit'}, at=bus.ago_s(100))
        bus.old_limit_sweep(self.c)
        self.assertEqual(len(self.refused()), 1)

    def test_a_refused_event_older_than_the_last_work_is_dead(self):
        # refused_restart_sweep skips an event that is older than last_seen: the scan must make a new one.
        self.add_event('refused', {'error': 'old_account_limit'}, at=bus.ago_s(3300))
        bus.old_limit_sweep(self.c)
        self.assertEqual(len(self.refused()), 2)
        bus.old_limit_sweep(self.c)
        self.assertEqual(len(self.refused()), 2)

    def test_a_refused_event_older_than_the_max_age_is_dead(self):
        # refused_restart_sweep does not read an event older than REFUSED_MAX_AGE (2026-12-04: 3 days stuck).
        old = bus.REFUSED_MAX_AGE + 3600
        self.set_session(started_at=bus.ago_s(old + 7200), last_seen=bus.ago_s(old + 3600))
        self.add_event('refused', {'error': 'old_account_limit'}, at=bus.ago_s(old))
        bus.old_limit_sweep(self.c)
        self.assertEqual(len(self.refused()), 2)

    def test_no_event_for_an_ended_or_parked_row_or_no_row(self):
        self.set_session(ended_at=bus.now())
        bus.old_limit_sweep(self.c)
        self.set_session(ended_at=None, parked_at=bus.now())
        bus.old_limit_sweep(self.c)
        self.listed = ['task-wzzzz']
        self.screens['task-wzzzz'] = IDLE
        bus.old_limit_sweep(self.c)
        self.assertEqual(self.refused(), [])

    def test_no_event_when_the_status_line_names_the_live_account(self):
        self.state = {'current': 'alpha'}
        bus.old_limit_sweep(self.c)
        self.assertEqual(self.refused(), [])

    def test_menu_gets_escape_and_no_refused_event(self):
        self.screens['task-wa'] = MENU
        bus.old_limit_sweep(self.c)
        self.assertEqual(self.keys, ['Escape'])
        self.assertEqual(self.refused(), [])

    def test_menu_escape_writes_one_limit_menu_closed_event(self):
        self.screens['task-wa'] = MENU
        bus.old_limit_sweep(self.c)
        self.assertEqual(self.events('limit-menu-closed'), [{'place': 'task-wa', 'key': 'escape', 'sweep': 'old-limit'}])

    def test_a_screen_with_no_key_writes_no_limit_menu_closed_event(self):
        bus.old_limit_sweep(self.c)  # idle screen: the refused event, no key
        self.assertEqual(self.events('limit-menu-closed'), [])

    def test_a_screen_in_motion_gets_no_event(self):
        seq = [IDLE, IDLE.replace('❯ \n', '❯ hi\n')]
        bus.place_screen = lambda host, place: seq.pop(0) if len(seq) > 1 else seq[0]
        bus.old_limit_sweep(self.c)
        self.assertEqual(self.refused(), [])

    def test_a_working_screen_gets_nothing(self):
        self.screens['task-wa'] = IDLE.replace('⏵⏵ auto mode on (shift+tab to cycle)', 'esc to interrupt')
        bus.old_limit_sweep(self.c)
        self.assertEqual((self.refused(), self.keys), ([], []))

    def test_cap_per_pull(self):
        names = [f'task-w{i}' for i in range(bus.OLD_LIMIT_PER_PULL + 2)]
        self.listed = names
        for i, n in enumerate(names):
            sid = f'{i:08d}-0000-0000-0000-' + '0' * 12
            with self.c:
                bus.touch(self.c, sid)
                self.c.execute("UPDATE sessions SET host='server', tmux=?, started_at=? WHERE session_id=?",
                               (n, bus.ago_s(7200), sid))
            self.screens[n] = IDLE
        bus.old_limit_sweep(self.c)
        self.assertEqual(len(self.refused()), bus.OLD_LIMIT_PER_PULL)

    def test_the_hook_event_at_an_open_limit_menu_gets_escape_then_exit(self):
        # claude-account sends its event while the limit menu is open: herdr-deliver finds no box (5). The sweep
        # closes the menu; the next pull types /exit. Before 2026-12-07 the session waited a day for the scan.
        self.add_event('refused', {'error': 'old_account_limit', 'tmux': ''}, at=bus.ago_s(100))
        self.screens['task-wa'] = MENU
        self.rc_tmux = 5
        bus.refused_restart_sweep(self.c)
        self.assertEqual(self.keys, ['Escape'])
        self.assertEqual(self.events('refused-exit'), [])
        self.screens['task-wa'], self.rc_tmux = IDLE, 0
        bus.refused_restart_sweep(self.c)
        self.assertEqual(len(self.events('refused-exit')), 1)

    def test_the_escape_at_the_menu_on_the_exit_path_writes_limit_menu_closed(self):
        self.add_event('refused', {'error': 'old_account_limit', 'tmux': ''}, at=bus.ago_s(100))
        self.screens['task-wa'] = MENU
        self.rc_tmux = 5
        bus.refused_restart_sweep(self.c)
        self.assertEqual(self.events('limit-menu-closed'),
                         [{'place': 'task-wa', 'key': 'escape', 'sweep': 'refused-restart'}])
        self.assertEqual(self.events('model-switched'), [])

    def test_the_enter_on_switch_to_opus_on_the_exit_path_writes_model_switched(self):
        self.add_event('refused', {'error': 'old_account_limit', 'tmux': ''}, at=bus.ago_s(100))
        self.screens['task-wa'] = T.MODEL_LIMIT_MENU  # a real menu screen, the cursor on «Switch to Opus»
        self.rc_tmux = 5
        bus.refused_restart_sweep(self.c)
        self.assertEqual(self.keys, ['Enter'])
        self.assertEqual(self.events('limit-menu-closed'),
                         [{'place': 'task-wa', 'key': 'opus', 'sweep': 'refused-restart'}])
        self.assertEqual(self.events('model-switched'),
                         [{'place': 'task-wa', 'to': 'opus', 'sweep': 'refused-restart'}])

    def test_no_key_on_the_exit_path_writes_no_limit_menu_closed(self):
        self.add_event('refused', {'error': 'old_account_limit', 'tmux': ''}, at=bus.ago_s(100))
        self.screens['task-wa'] = ''
        self.rc_tmux = 5
        bus.refused_restart_sweep(self.c)
        self.assertEqual(self.events('limit-menu-closed'), [])

    def test_the_server_sweep_leaves_a_laptop_row(self):
        self.set_session(host='local', tmux=None, pane='w4:p1')
        self.add_event('refused', {'error': 'old_account_limit'}, at=bus.ago_s(100))
        bus.refused_restart_sweep(self.c)
        self.assertEqual((self.tmux_calls, self.pane_calls), ([], []))


PANE = 'w4:p1'
SHELL = "Resume this session with:\nclaude --resume x\n➜  work \n"
SHELL_A = f"Resume this session with:\nclaude --resume {A}\n➜  work \n"  # what /exit leaves in the pane of A


class LaptopOldLimitTest(T.DeliverBase):
    """The same restart for a laptop session (a Herdr pane): the scan, the guards before /exit, the resume."""
    PATCHED = T.DeliverBase.PATCHED + ('place_screen', 'press_key', 'account_switch', 'account_state', 'laptop_agents',
                                       'pane_claude', 'herdr_panes', 'tell_account_move', 'deliver', 'harness_alarm')

    def setUp(self):
        super().setUp()
        self.keys, self.reads, self.cards, self.delivered, self.alarms, self.herdr_calls = [], [], [], [], [], []
        self.screens = {PANE: IDLE}
        self.live = {A: (PANE, 'idle', False)}
        self.switch = [bus.ago_s(3600), True]
        self.state = {'current': 'beta'}
        self.panes, self.claude = [{'pane_id': PANE, 'tab_id': 'w4:t1', 'focused': False}], False

        def screen(host, place):
            self.reads.append((host, place))
            return self.screens.get(place, '')
        bus.place_screen = screen
        bus.press_key = lambda host, place, key: self.keys.append((host, place, key)) or True
        bus.account_switch = lambda: tuple(self.switch)
        bus.account_state = lambda: self.state
        bus.laptop_agents = lambda: None if self.live is None else dict(self.live)
        bus.pane_claude = lambda pane: self.claude
        bus.herdr_panes = lambda: self.panes
        bus.herdr = lambda *a, timeout=15: self.herdr_calls.append(a) or ''
        bus.tell_account_move = lambda c, sid, about, accounts, place=None: self.cards.append((sid, accounts)) or 'new'
        bus.deliver = lambda c, sid, text, **kw: self.delivered.append((sid, text, kw)) or 'ok: woke'
        bus.harness_alarm = lambda key, title, text='', **kw: self.alarms.append((title, text, kw)) or True
        self.set_session(host='local', pane='old-pane', started_at=bus.ago_s(7200), last_seen=bus.ago_s(3000))

    def events(self, typ):
        return [json.loads(r['data']) for r in self.c.execute('SELECT data FROM events WHERE type=?', (typ,))]

    def add_event(self, typ, data, at=None):
        with self.c:
            self.c.execute('INSERT INTO events VALUES(?,?,?,?)', (at or bus.now(), A, typ, json.dumps(data)))

    def refuse(self, age=100, error='old_account_limit'):
        self.add_event('refused', {'error': error, 'tmux': ''}, at=bus.ago_s(age))

    # ---- the scan
    def test_scan_gives_one_event_for_an_idle_old_login(self):
        lines = bus.laptop_old_limit_sweep(self.c)
        self.assertEqual(self.events('refused'), [{'error': 'old_account_limit', 'pane': PANE, 'source': 'scan'}])
        self.assertEqual(len(lines), 1)
        bus.laptop_old_limit_sweep(self.c)
        self.assertEqual(len(self.events('refused')), 1)
        self.assertEqual(self.keys, [])

    def test_scan_reads_no_pane_of_a_working_session_or_with_no_switch(self):
        self.live = {A: (PANE, 'working', False)}
        bus.laptop_old_limit_sweep(self.c)
        self.live = {A: (PANE, 'idle', False)}
        for sw in ([None, True], [bus.ago_s(3600), False]):
            self.switch = sw
            bus.laptop_old_limit_sweep(self.c)
        self.assertEqual((self.reads, self.events('refused')), ([], []))

    def test_scan_skips_a_process_that_started_after_the_switch(self):
        self.set_session(started_at=bus.ago_s(600))
        bus.laptop_old_limit_sweep(self.c)
        self.assertEqual(self.reads, [])  # the row's start alone rules it out: no pane read
        self.add_event('cleared-from', {'from': 'no-such-id'}, at=bus.ago_s(600))
        bus.laptop_old_limit_sweep(self.c)
        self.assertEqual(self.events('refused'), [])
        self.set_session(started_at=bus.ago_s(7200))
        self.add_event('start', {'source': 'resume'}, at=bus.ago_s(300))
        bus.laptop_old_limit_sweep(self.c)
        self.assertEqual(self.events('refused'), [])

    def test_scan_sees_a_clear_after_the_switch(self):
        # the switch 3600 s ago, the process before it, a /clear after it, and no `refused` event of the hook
        old = '99999999-9999-4999-8999-999999999999'
        with self.c:
            self.c.execute("INSERT INTO sessions(session_id, host, started_at, ended_at) VALUES(?, 'local', ?, ?)",
                           (old, bus.ago_s(9000), bus.ago_s(3500)))
            self.c.execute('INSERT INTO events VALUES(?,?,?,?)', (bus.ago_s(60), old, 'start', '{}'))  # resumed elsewhere
        self.set_session(started_at=bus.ago_s(3500), last_seen=bus.ago_s(3000))
        self.add_event('cleared-from', {'from': old}, at=bus.ago_s(3500))
        bus.laptop_old_limit_sweep(self.c)
        self.assertEqual(self.events('refused'), [{'error': 'old_account_limit', 'pane': PANE, 'source': 'scan'}])

    def test_a_compact_does_not_take_the_start_of_another_session(self):
        old = '99999999-9999-4999-8999-999999999999'
        with self.c:
            self.c.execute("INSERT INTO sessions(session_id, host, started_at) VALUES(?, 'local', ?)", (old, bus.ago_s(9000)))
        self.set_session(started_at=bus.ago_s(9500))
        self.add_event('start', {'source': 'resume'}, at=bus.ago_s(300))
        self.add_event('cleared-from', {'from': old}, at=bus.ago_s(200))
        bus.laptop_old_limit_sweep(self.c)
        self.assertEqual(self.events('refused'), [])

    def test_scan_skips_ended_parked_and_server_rows(self):
        for cols in ({'ended_at': bus.now()}, {'ended_at': None, 'parked_at': bus.now()},
                     {'parked_at': None, 'host': 'server'}):
            self.set_session(**cols)
            bus.laptop_old_limit_sweep(self.c)
        self.assertEqual((self.reads, self.events('refused')), ([], []))

    def test_scan_menu_gets_escape_and_no_refused_event(self):
        self.screens[PANE] = MENU
        bus.laptop_old_limit_sweep(self.c)
        self.assertEqual(self.keys, [('local', PANE, 'Escape')])
        self.assertEqual(self.events('refused'), [])

    def test_scan_menu_escape_writes_one_limit_menu_closed_event(self):
        self.screens[PANE] = MENU
        bus.laptop_old_limit_sweep(self.c)
        self.assertEqual(self.events('limit-menu-closed'), [{'place': PANE, 'key': 'escape', 'sweep': 'laptop-old-limit'}])

    def test_scan_with_no_key_writes_no_limit_menu_closed_event(self):
        self.screens[PANE] = MENU
        self.live = {A: (PANE, 'idle', True)}  # the focused pane: no key yet
        bus.laptop_old_limit_sweep(self.c)
        self.assertEqual((self.keys, self.events('limit-menu-closed')), ([], []))

    def test_scan_leaves_the_menu_of_the_focused_pane_for_a_time(self):
        self.screens[PANE] = MENU
        self.live = {A: (PANE, 'idle', True)}
        bus.laptop_old_limit_sweep(self.c)
        self.assertEqual(self.keys, [])
        with mock.patch.object(bus, 'seen_for', lambda name, key, gap=300: bus.LAPTOP_FOCUS_WAIT + 1):
            bus.laptop_old_limit_sweep(self.c)
        self.assertEqual(self.keys, [('local', PANE, 'Escape')])

    def test_scan_does_nothing_when_herdr_does_not_answer(self):
        self.live = None
        bus.laptop_old_limit_sweep(self.c)
        self.assertEqual((self.reads, self.events('refused')), ([], []))

    def test_scan_types_nothing_at_the_account_dialog_or_a_draft(self):
        for screen in (DIALOG, IDLE.replace('❯ \n', '❯ espera\n'), SHELL):
            self.screens[PANE] = screen
            bus.laptop_old_limit_sweep(self.c)
        self.assertEqual((self.keys, self.events('refused')), ([], []))

    def test_scan_skips_the_live_account_and_a_live_event(self):
        self.state = {'current': 'alpha'}
        bus.laptop_old_limit_sweep(self.c)
        self.state = {'current': 'beta'}
        self.refuse()
        bus.laptop_old_limit_sweep(self.c)
        self.assertEqual(len(self.events('refused')), 1)

    # ---- /exit
    def test_exit_goes_to_the_pane_that_herdr_lists_now(self):
        self.refuse()
        bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual(self.pane_calls, [(PANE, '/exit')])  # not sessions.pane ('old-pane')
        self.assertEqual(self.tmux_calls, [])
        self.assertEqual([e['place'] for e in self.events('refused-exit')], [PANE])
        bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual(len(self.pane_calls), 1)

    def test_no_exit_while_a_turn_runs_or_herdr_lists_no_pane(self):
        self.refuse()
        for live in ({A: (PANE, 'working', False)}, {}, None):
            self.live = live
            bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual((self.pane_calls, self.keys, self.reads), ([], [], []))

    def waited(self, seconds):
        return mock.patch.object(bus, 'seen_for', lambda name, key, gap=300: seconds)

    def test_the_focused_pane_waits(self):
        self.live = {A: (PANE, 'idle', True)}
        self.set_session(last_seen=bus.ago_s(9000), started_at=bus.ago_s(9500))
        self.refuse(age=8000)  # an old refusal: the wait counts from the first look of the sweep, not from it
        bus.refused_restart_sweep(self.c, 'local')
        with self.waited(bus.LAPTOP_FOCUS_WAIT - 1):
            bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual((self.pane_calls, self.reads, self.events('refused-skip')), ([], [], []))
        with self.waited(bus.LAPTOP_FOCUS_WAIT):
            bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual(self.pane_calls, [(PANE, '/exit')])

    def test_no_key_at_the_account_dialog_and_one_card(self):
        self.refuse()
        self.screens[PANE] = DIALOG
        bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual((self.pane_calls, self.keys), ([], []))
        self.assertEqual(self.cards, [(A, ('alice@example.com', 'bob@example.org'))])

    def test_no_exit_into_a_draft_a_running_turn_or_a_shell(self):
        self.refuse()
        for screen in (IDLE.replace('❯ \n', '❯ espera\n'), SHELL, '',
                       IDLE.replace('⏵⏵ auto mode on (shift+tab to cycle)', 'esc to interrupt'),
                       f"  ⏺ Listo.\n\n{RULE}\n❯ \n{RULE}\n{STATUS}"):  # idle, but the limit line is not the last output
            self.screens[PANE] = screen
            bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual((self.pane_calls, self.keys), ([], []))

    def test_no_exit_when_the_second_capture_differs(self):
        self.refuse()
        seq = [IDLE, IDLE.replace('❯ \n', '❯ h\n')]
        bus.place_screen = lambda host, place: seq.pop(0) if len(seq) > 1 else seq[0]
        bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual(self.pane_calls, [])

    def test_the_limit_menu_gets_escape_then_exit(self):
        self.refuse()
        self.screens[PANE] = MENU
        bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual((self.keys, self.pane_calls), ([('local', PANE, 'Escape')], []))
        self.screens[PANE] = IDLE
        bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual(self.pane_calls, [(PANE, '/exit')])

    def test_the_pane_check_escape_writes_one_limit_menu_closed_event(self):
        self.refuse()
        self.screens[PANE] = MENU
        bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual(self.events('limit-menu-closed'), [{'place': PANE, 'key': 'escape', 'sweep': 'refused-restart'}])

    def test_the_pane_check_with_no_key_writes_no_limit_menu_closed_event(self):
        self.refuse()
        self.screens[PANE] = DIALOG  # the account dialog: no key
        bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual(self.events('limit-menu-closed'), [])

    def test_a_refused_login_needs_only_an_idle_empty_box(self):
        self.refuse(error='oauth_org_not_allowed')
        self.screens[PANE] = f"  ⎿  API Error: 403 OAuth\n\n{RULE}\n❯ \n{RULE}\n{STATUS}"
        bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual(self.pane_calls, [(PANE, '/exit')])

    def test_a_screen_that_never_gets_free_is_reported_once(self):
        self.set_session(last_seen=bus.ago_s(9000), started_at=bus.ago_s(9500))
        self.refuse(age=8000)
        self.screens[PANE] = IDLE.replace('❯ \n', '❯ espera\n')
        self.assertEqual(bus.refused_restart_sweep(self.c, 'local'), [])  # an old refusal, the first look: no report
        with self.waited(bus.LAPTOP_GIVE_UP):
            lines = bus.refused_restart_sweep(self.c, 'local')
            self.assertIn('no quedó libre', lines[0])
            self.assertEqual([e['why'] for e in self.events('refused-skip')], ['no-free-screen'])
            self.assertEqual(bus.refused_restart_sweep(self.c, 'local'), [])
        self.assertEqual((self.pane_calls, self.keys, len(self.alarms)), ([], [], 1))

    def test_no_give_up_when_herdr_does_not_answer_or_a_menu_got_escape(self):
        self.refuse()
        with self.waited(bus.LAPTOP_GIVE_UP + 1):
            self.live = None
            bus.refused_restart_sweep(self.c, 'local')
            self.live, self.screens[PANE] = {A: (PANE, 'idle', False)}, MENU
            bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual(self.events('refused-skip'), [])
        self.assertEqual(self.keys, [('local', PANE, 'Escape')])

    def test_no_input_box_at_the_model_menu_gets_no_key(self):
        self.refuse()
        self.rc = 5
        with mock.patch.object(bus, 'answer_limit_screen', lambda host, place, out=None, **kw: 'model'):
            bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual((self.keys, self.events('refused-exit')), ([], []))

    def test_no_input_box_at_the_limit_menu_gets_escape(self):
        self.refuse(error='oauth_org_not_allowed')
        self.screens[PANE] = f"  ⎿  API Error: 403 OAuth\n\n{RULE}\n❯ \n{RULE}\n{STATUS}"
        seq = [self.screens[PANE]] * 2 + [MENU]  # the menu comes up between the two looks and the /exit
        bus.place_screen = lambda host, place: seq.pop(0) if len(seq) > 1 else seq[0]
        self.rc = 5
        bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual(self.keys, [('local', PANE, 'Escape')])
        self.assertEqual(self.events('refused-exit'), [])
        self.assertEqual(self.events('limit-menu-closed'), [{'place': PANE, 'key': 'escape', 'sweep': 'refused-restart'}])

    def test_no_exit_for_a_session_that_worked_after_the_refusal_or_a_new_process(self):
        self.refuse(age=4000)  # older than last_seen
        bus.refused_restart_sweep(self.c, 'local')
        self.set_session(last_seen=bus.ago_s(5000))
        self.add_event('start', {'source': 'resume'}, at=bus.ago_s(300))  # a process newer than the switch
        bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual(self.pane_calls, [])

    def test_loop_guard(self):
        self.refuse()
        for i in range(bus.REFUSED_LOOP_MAX):
            self.add_event('refused-exit', {'refused_at': 'x%d' % i, 'place': PANE}, at=bus.ago_s(600))
        lines = bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual(self.pane_calls, [])
        self.assertEqual([e['why'] for e in self.events('refused-skip')], ['loop'])
        self.assertIn('No reinicié', lines[0])
        self.assertEqual(self.alarms[0][0], 'Sesiones movidas a la cuenta activa')
        self.assertEqual(self.alarms[0][2], {})  # a restart not done keeps the push

    # ---- the resume
    def exit_sent(self):
        self.refuse()
        bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual(self.pane_calls, [(PANE, '/exit')])

    def ended(self):
        self.exit_sent()
        self.set_session(ended_at=bus.now())
        self.live, self.screens[PANE] = {}, SHELL_A

    def test_resume_after_the_end_closes_the_old_tab(self):
        self.exit_sent()
        bus.refused_restart_sweep(self.c, 'local')  # the row is still live: no resume
        self.assertEqual(self.delivered, [])
        self.set_session(ended_at=bus.now())
        self.live, self.screens[PANE] = {}, SHELL_A
        lines = bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual(self.herdr_calls, [('tab', 'close', 'w4:t1')])
        self.assertEqual([(d[0], d[1]) for d in self.delivered], [(A, bus.OLD_LIMIT_WAKE_TEXT)])
        self.assertTrue(self.delivered[0][2]['ref'].startswith('refused-restart:'))
        self.assertEqual(len(self.events('refused-restart')), 1)
        self.assertIn('Reinicié con la cuenta nueva', lines[0])
        self.assertIn('(laptop)', lines[0])
        self.assertNotIn('No reinicié', lines[0])
        self.assertEqual(self.alarms[-1][2], {'log_only': True})  # all restarted: log only, no push
        bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual((len(self.delivered), len(self.herdr_calls)), (1, 1))

    def test_no_resume_while_a_claude_may_run_there(self):
        self.ended()
        self.live = {A: (PANE, 'idle', False)}
        bus.refused_restart_sweep(self.c, 'local')  # Herdr still lists it
        for runs in (True, None):  # the old process still closes, or the owner's own resume; or not known
            self.live, self.claude = {}, runs
            bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual((self.delivered, self.herdr_calls), ([], []))

    def test_no_resume_when_herdr_does_not_answer_and_a_report_after_the_wait(self):
        self.ended()
        self.live = None
        bus.refused_restart_sweep(self.c, 'local')
        self.live, self.panes = {}, None
        bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual((self.delivered, self.herdr_calls), ([], []))
        with self.c:
            self.c.execute("UPDATE events SET at=? WHERE type='refused-exit'", (bus.ago_s(bus.REFUSED_EXIT_WAIT + 5),))
            self.c.execute("UPDATE sessions SET ended_at=?", (bus.now(),))
        lines = bus.refused_restart_sweep(self.c, 'local')
        self.assertIn('reanúdala a mano', lines[0])
        self.assertEqual(self.delivered, [])

    def test_resume_leaves_a_tab_that_is_not_surely_the_empty_one(self):
        cases = (dict(panes=[{'pane_id': PANE, 'tab_id': 'w4:t1', 'focused': True}]),  # the owner looks at it
                 dict(panes=[{'pane_id': PANE, 'tab_id': 'w4:t1', 'focused': False},
                             {'pane_id': 'w4:p2', 'tab_id': 'w4:t1', 'focused': False}]),  # a split tab
                 dict(screen=SHELL))  # a shell of something else: the pane id went to another pane
        one = self.panes
        self.ended()
        t_r = self.events('refused-exit')[0]['refused_at']
        for case in cases:
            self.panes = case.get('panes', one)
            self.screens[PANE] = case.get('screen', SHELL_A)
            self.assertFalse(bus.close_exit_tab(self.c, A, t_r))
        self.claude, self.panes, self.screens[PANE] = True, one, SHELL_A
        self.assertFalse(bus.close_exit_tab(self.c, A, t_r))  # a Claude runs there
        self.claude, self.screens[PANE] = False, SHELL
        bus.refused_restart_sweep(self.c, 'local')  # the resume starts; the tab stays
        self.assertEqual((len(self.delivered), self.herdr_calls), (1, []))
        self.screens[PANE] = SHELL_A
        self.assertTrue(bus.close_exit_tab(self.c, A, t_r))  # the same call closes the sure case

    def test_no_resume_when_a_start_event_came_while_the_row_looks_closed(self):
        self.exit_sent()
        with self.c:
            self.c.execute("UPDATE events SET at=? WHERE type='refused-exit'", (bus.ago_s(40),))
        self.set_session(ended_at=bus.ago_s(30))
        self.live, self.panes = {}, []  # the owner resumed it in a new tab; Herdr does not name the session yet
        self.add_event('start', {'source': 'resume'}, at=bus.ago_s(5))
        self.assertEqual(bus.refused_restart_sweep(self.c, 'local'), [])
        self.assertEqual((self.delivered, len(self.events('refused-restart'))), ([], 1))

    def test_resume_when_the_pane_is_gone(self):
        self.ended()
        self.panes = []
        bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual((len(self.delivered), self.herdr_calls), (1, []))

    def test_resume_when_another_session_has_the_pane(self):
        self.ended()
        self.live, self.claude = {T.B: (PANE, 'working', True)}, True
        bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual((len(self.delivered), self.herdr_calls), (1, []))

    def test_a_new_process_by_another_path_ends_the_work(self):
        self.exit_sent()
        with self.c:  # the /exit was long ago; then the owner resumed the session himself
            self.c.execute("UPDATE events SET at=? WHERE type='refused-exit'", (bus.ago_s(bus.REFUSED_EXIT_WAIT + 5),))
        self.add_event('start', {'source': 'resume'}, at=bus.ago_s(20))
        lines = bus.refused_restart_sweep(self.c, 'local')
        self.assertEqual((self.delivered, lines, self.alarms), ([], [], []))
        self.assertEqual(len(self.events('refused-restart')), 1)

    def test_no_end_after_the_wait_is_reported(self):
        self.exit_sent()
        with self.c:
            self.c.execute("UPDATE events SET at=? WHERE type='refused-exit'", (bus.ago_s(bus.REFUSED_EXIT_WAIT + 5),))
        lines = bus.refused_restart_sweep(self.c, 'local')
        self.assertIn('no se cerró', lines[0])
        self.assertEqual(self.delivered, [])

    # ---- the hook and pull
    def test_the_hook_records_the_start_of_a_laptop_process(self):
        for src in ('resume', 'compact'):
            bus.hook(json.dumps({'session_id': A, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name,
                                 'source': src}), pre={'pane': PANE}, c=self.c)  # pre: the laptop's path (dbd)
        bus.hook(json.dumps({'session_id': T.B, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name,
                             'source': 'startup'}), host='vm-1', pre={}, c=self.c)
        got = [(r['session_id'], json.loads(r['data'])) for r in self.c.execute("SELECT * FROM events WHERE type='start'")]
        self.assertEqual(got, [(A, {'source': 'resume'})])

    def test_pull_runs_both_steps_on_the_laptop_only(self):
        calls = []
        with mock.patch.object(bus, 'laptop_old_limit_sweep', lambda c: calls.append('scan') or []), \
                mock.patch.object(bus, 'refused_restart_sweep', lambda c, host=bus.SERVER_LABEL: calls.append(host) or []), \
                mock.patch.object(bus, 'old_limit_sweep', lambda c: calls.append('server-scan') or []):
            with mock.patch.dict(os.environ, {'AGENT_BUS_ROLE': 'client'}):
                bus.pull(self.c)
                bus.pull(self.c)  # the scan waits LAPTOP_SCAN_EVERY; the restart sweep runs at each pull
            self.assertEqual(calls, ['scan', 'local', 'local'])
            del calls[:]
            with mock.patch.dict(os.environ, {'AGENT_BUS_ROLE': 'server'}):
                bus.pull(self.c)
            self.assertEqual(calls, ['server-scan', bus.SERVER_LABEL])


class SweepLogTest(T.DeliverBase):
    """limit-sweeps.jsonl: what the limit sweeps did and why they did not act (sweep_log, sweep_log_once, limit-log)."""
    PATCHED = T.DeliverBase.PATCHED + ('place_screen', 'press_key', 'account_switch', 'account_state', 'deliver',
                                       'harness_alarm')

    def setUp(self):
        super().setUp()
        self.keys, self.alarms, self.delivered = [], [], []
        self.screens = {'task-wa': IDLE}
        self.switch = [bus.ago_s(3600), True]
        self.state = {'current': 'apple'}

        def ssh(cmd, timeout=40):
            return (0, 'task-wa') if 'list-sessions' in cmd else (1, '')
        bus.ssh = ssh
        bus.place_screen = lambda host, place: self.screens.get(place, '')
        bus.press_key = lambda host, place, key: self.keys.append(key) or True
        bus.account_switch = lambda: tuple(self.switch)
        bus.account_state = lambda: self.state
        bus.deliver = lambda c, sid, text, **kw: self.delivered.append(sid) or 'ok: woke'
        bus.harness_alarm = lambda key, title, text='', **kw: self.alarms.append(title) or True
        self.set_session(host='server', tmux='task-wa', started_at=bus.ago_s(7200), last_seen=bus.ago_s(3000))

    def lines(self):
        try:
            with open(bus.sweep_log_path()) as fh:
                return [json.loads(l) for l in fh.read().splitlines()]
        except OSError:
            return []

    def of(self, action):
        return [e for e in self.lines() if e['action'] == action]

    def add_event(self, typ, data, at=None):
        with self.c:
            self.c.execute('INSERT INTO events VALUES(?,?,?,?)', (at or bus.now(), A, typ, json.dumps(data)))

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            bus.cli(list(argv))
        return out.getvalue()

    def test_a_scan_event_writes_one_line_with_no_screen_text(self):
        bus.old_limit_sweep(self.c)
        bus.old_limit_sweep(self.c)
        got = self.of('refused-event')
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0]['sweep'], got[0]['session'], got[0]['place'], got[0]['view']),
                         ('old-limit', A[:8], 'task-wa', 'idle'))
        self.assertEqual(got[0]['host'], bus.this_host())
        with open(bus.sweep_log_path()) as fh:
            raw = fh.read()
        for word in ('hit your', 'weekly limit', 'usage-credits', 'alpha'):
            self.assertNotIn(word, raw)

    def test_the_state_lines_are_written_on_change_only(self):
        bus.old_limit_sweep(self.c)
        bus.old_limit_sweep(self.c)
        self.assertEqual([e['action'] for e in self.lines() if e['why'] is None and e['action'] == 'armed'], ['armed'])
        self.switch = [None, True]
        bus.old_limit_sweep(self.c)
        bus.old_limit_sweep(self.c)
        self.switch = [bus.ago_s(3600), False]
        bus.old_limit_sweep(self.c)
        idle = [e['why'] for e in self.of('idle')]
        self.assertEqual(idle, ['no account switch known', 'no free account'])

    def test_an_escape_on_the_menu_writes_a_key_line(self):
        self.screens['task-wa'] = MENU
        bus.old_limit_sweep(self.c)
        got = self.of('key')
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0]['key'], got[0]['menu'], got[0]['sweep'], got[0]['place']),
                         ('escape', 'limit', 'old-limit', 'task-wa'))

    def test_a_repeated_skip_is_one_line_and_a_new_reason_is_a_new_line(self):
        self.state = {'current': 'alpha'}  # the status line names the live account
        for _ in range(3):
            bus.old_limit_sweep(self.c)
        self.assertEqual([e['why'] for e in self.of('skip')], ['status line names the live account'])
        self.add_event('refused', {'error': 'old_account_limit'}, at=bus.ago_s(100))
        for _ in range(3):
            bus.old_limit_sweep(self.c)
        self.assertEqual([e['why'] for e in self.of('skip')],
                         ['status line names the live account', 'a live refused event exists'])

    def test_a_skip_is_written_again_after_the_repeat_time(self):
        self.assertTrue(bus.sweep_log_once('k', 'old-limit', 'skip', 'x'))
        self.assertFalse(bus.sweep_log_once('k', 'old-limit', 'skip', 'x'))
        real = bus.time.time()
        with mock.patch.object(bus.time, 'time', lambda: real + bus.SWEEP_LOG_REPEAT + 5):
            self.assertTrue(bus.sweep_log_once('k', 'old-limit', 'skip', 'x'))
            self.assertFalse(bus.sweep_log_once('k', 'old-limit', 'skip', 'x', repeat=None))

    def test_the_throttle_map_drops_old_keys(self):
        path = os.path.join(bus.state_dir(), 'limit-sweeps-last.json')
        with open(path, 'w') as fh:
            json.dump({'old': {'a': 'skip', 'w': 'x', 't': 1.0}, 'bad': 5}, fh)
        bus.sweep_log_once('new', 'old-limit', 'skip', 'y')
        with open(path) as fh:
            self.assertEqual(list(json.load(fh)), ['new'])

    def test_exit_and_restart_lines(self):
        self.add_event('refused', {'error': 'old_account_limit', 'tmux': 'task-wa'}, at=bus.ago_s(100))
        bus.refused_restart_sweep(self.c)
        got = self.of('exit')
        self.assertEqual((len(got), got[0]['rc'], got[0]['place'], got[0]['sweep']), (1, 0, 'task-wa', 'refused-restart'))
        self.set_session(ended_at=bus.now())
        bus.refused_restart_sweep(self.c)
        restart = self.of('restart')
        self.assertEqual(len(restart), 1)
        self.assertEqual((restart[0]['session'], restart[0]['outcome']), (A[:8], 'ok: woke'))
        self.assertEqual(len(self.of('alarm')), 1)

    def test_a_restart_by_another_path_writes_a_line(self):
        self.add_event('refused', {'error': 'old_account_limit', 'tmux': 'task-wa'}, at=bus.ago_s(100))
        bus.refused_restart_sweep(self.c)
        with self.c:
            self.c.execute("UPDATE events SET at=? WHERE type='refused-exit'", (bus.ago_s(60),))
        self.add_event('start', {'source': 'resume'})
        bus.refused_restart_sweep(self.c)
        self.assertEqual([e['outcome'] for e in self.of('restart')], ['a new process started by another path'])

    def test_the_loop_guard_writes_a_skip_line(self):
        self.add_event('refused', {'error': 'old_account_limit', 'tmux': 'task-wa'}, at=bus.ago_s(100))
        for i in range(bus.REFUSED_LOOP_MAX):
            self.add_event('refused-exit', {'refused_at': 'x%d' % i, 'place': 'task-wa'}, at=bus.ago_s(600))
        bus.refused_restart_sweep(self.c)
        got = self.of('skip')
        self.assertEqual([(e['why'], e['sweep'], e['session']) for e in got], [('loop', 'refused-restart', A[:8])])

    def test_a_pending_refusal_with_no_switch_writes_one_skip_line(self):
        self.switch = [None, True]
        self.add_event('refused', {'error': 'old_account_limit', 'tmux': 'task-wa'}, at=bus.ago_s(100))
        for _ in range(3):
            bus.refused_restart_sweep(self.c)
        self.assertEqual([e['why'] for e in self.of('skip')], ['no switch since the process start'])

    def test_rotation_at_the_size_cap(self):
        with mock.patch.object(bus, 'SWEEP_LOG_MAX', 200):
            for i in range(6):
                self.assertTrue(bus.sweep_log('old-limit', 'skip', sid=A, why='n%d' % i))
        path = bus.sweep_log_path()
        self.assertTrue(os.path.exists(path + '.1'))
        self.assertLess(os.path.getsize(path), 600)
        self.assertFalse(os.path.exists(path + '.2'))

    def test_sweep_log_never_raises(self):
        os.makedirs(bus.sweep_log_path())  # the path is a directory
        self.assertFalse(bus.sweep_log('old-limit', 'skip'))
        self.assertFalse(bus.sweep_log_once('k', 'old-limit', 'skip'))
        os.rmdir(bus.sweep_log_path())
        with mock.patch('builtins.open', side_effect=PermissionError('read-only')):
            self.assertFalse(bus.sweep_log('old-limit', 'skip'))
        d = os.path.join(self.tmp.name, 'ro')
        os.makedirs(d)
        with mock.patch.object(bus, 'state_dir', lambda: d):
            os.chmod(d, 0o500)
            try:
                bus.sweep_log('old-limit', 'skip')  # no exception, whoever runs the test
            finally:
                os.chmod(d, 0o700)

    def test_limit_log_prints_filters_and_reads_the_old_file(self):
        self.assertEqual(self.run_cli('limit-log').strip(), 'no limit-sweep lines')
        bus.sweep_log('old-limit', 'refused-event', sid=A, name='Ana', place='task-wa', view='idle')
        bus.sweep_log('laptop-old-limit', 'skip', sid=T.B, name='Beto', place='w4:p1', why='focused pane: the owner may choose')
        old = {'at': bus.ago_s(3 * 86400), 'host': 'local', 'sweep': 'old-limit', 'action': 'key', 'session': A[:8],
               'name': 'Ana', 'place': 'task-wa', 'why': None, 'key': 'escape'}
        with open(bus.sweep_log_path() + '.1', 'w') as fh:
            fh.write(json.dumps(old) + '\nnot json\n')
        out = self.run_cli('limit-log', '--all').strip().splitlines()
        self.assertEqual(len(out), 2)
        self.assertIn('old-limit  refused-event  Ana  task-wa  view=idle', out[0])
        self.assertIn('focused pane: the owner may choose', out[1])
        self.assertEqual(len(self.run_cli('limit-log', '--all', '--since', '7d').strip().splitlines()), 3)
        self.assertEqual(len(self.run_cli('limit-log', '--all', '--since', bus.ago_s(3600)).strip().splitlines()), 2)
        by_id = self.run_cli('limit-log', '--all', '--since', '7d', '--session', A[:6]).strip().splitlines()
        self.assertEqual(len(by_id), 2)
        by_name = self.run_cli('limit-log', '--all', '--session', 'beto').strip().splitlines()
        self.assertEqual(len(by_name), 1)
        rows = [json.loads(l) for l in self.run_cli('limit-log', '--all', '--json', '-n', '1').strip().splitlines()]
        self.assertEqual([r['action'] for r in rows], ['skip'])
        self.assertEqual(self.run_cli('limit-log', '--session', 'nobody').strip(), 'no limit-sweep lines')

    def test_the_delivery_path_writes_a_sweep_line_with_its_session(self):
        self.rc_tmux = 5
        self.screens['task-wa'] = T.LIMIT_MENU
        self.assertIn('Escape closed it', self.saved['deliver'](self.c, A, 'continue'))
        got = [e for e in self.lines() if e['action'] == 'key']
        self.assertEqual([(e['sweep'], e['session'], e['name'], e['key']) for e in got],
                         [('delivery', A[:8], 'task-wa', 'escape')])

    def test_the_delivery_path_logs_the_model_switch_to_opus(self):
        self.rc_tmux = 5
        self.screens['task-wa'] = T.MODEL_LIMIT_MENU
        self.assertIn('Enter chose', self.saved['deliver'](self.c, A, 'continue'))
        ev = {r['type']: json.loads(r['data']) for r in self.c.execute(
            "SELECT type, data FROM events WHERE session_id=? AND type IN ('limit-menu-closed','model-switched')", (A,))}
        self.assertEqual(sorted(ev), ['limit-menu-closed', 'model-switched'])
        self.assertEqual(ev['model-switched']['to'], 'opus')
        self.assertEqual(ev['model-switched']['place'], 'task-wa')
        self.assertEqual(ev['model-switched']['delivery'], ev['limit-menu-closed']['delivery'])

    def test_an_escape_on_the_delivery_path_logs_no_model_switch(self):
        self.rc_tmux = 5
        self.screens['task-wa'] = T.LIMIT_MENU
        self.saved['deliver'](self.c, A, 'continue')
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='model-switched'").fetchone()[0], 0)

    def run_cli_err(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            bus.cli(list(argv))
        return out.getvalue(), err.getvalue()

    def test_limit_log_hides_skip_lines_unless_all(self):
        bus.sweep_log('old-limit', 'key', sid=A, name='Ana', key='escape')
        bus.sweep_log('old-limit', 'skip', sid=A, name='Ana', why='wait one')
        bus.sweep_log('old-limit', 'skip', sid=A, name='Ana', why='wait two')
        bus.sweep_log('old-limit', 'refused-event', sid=A, name='Ana')
        out, err = self.run_cli_err('limit-log')
        self.assertEqual(len(out.strip().splitlines()), 2)
        self.assertNotIn('skip', out)
        self.assertEqual(err.strip(), '2 skip lines hidden (--all shows them)')
        out, err = self.run_cli_err('limit-log', '--all')
        self.assertEqual(len(out.strip().splitlines()), 4)
        self.assertEqual(err, '')
        # -n counts after the filter: the last 2 lines are skips, but -n 2 still gives the 2 other lines
        out, err = self.run_cli_err('limit-log', '-n', '1')
        self.assertIn('refused-event', out)
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertEqual(err.strip(), '2 skip lines hidden (--all shows them)')

    def test_limit_log_json_stdout_holds_only_json_lines(self):
        bus.sweep_log('old-limit', 'key', sid=A, name='Ana', key='escape')
        bus.sweep_log('old-limit', 'skip', sid=A, name='Ana', why='wait')
        out, err = self.run_cli_err('limit-log', '--json')
        rows = [json.loads(l) for l in out.strip().splitlines()]
        self.assertEqual([r['action'] for r in rows], ['key'])
        self.assertIn('1 skip lines hidden', err)
        out, _ = self.run_cli_err('limit-log', '--json', '--all')
        self.assertEqual([json.loads(l)['action'] for l in out.strip().splitlines()], ['key', 'skip'])

    def test_limit_log_with_only_skip_lines_says_none_and_counts_them(self):
        bus.sweep_log('old-limit', 'skip', sid=A, name='Ana', why='wait')
        out, err = self.run_cli_err('limit-log')
        self.assertEqual(out.strip(), 'no limit-sweep lines')
        self.assertEqual(err.strip(), '1 skip lines hidden (--all shows them)')

    def test_the_help_names_limit_log(self):
        self.assertIn('agent-bus limit-log', bus.__doc__)

    def test_pull_writes_an_error_line_when_a_sweep_raises(self):
        def boom(c, *a):
            raise RuntimeError('boom ' + 'x' * 300)
        with mock.patch.object(bus, 'old_limit_sweep', boom), \
                mock.patch.object(bus, 'model_limit_sweep', lambda c: []), \
                mock.patch.object(bus, 'refused_restart_sweep', lambda c, host=bus.SERVER_LABEL: []):
            with mock.patch.dict(os.environ, {'AGENT_BUS_ROLE': 'server'}):
                bus.pull(self.c)
        got = self.of('error')
        self.assertEqual([e['sweep'] for e in got], ['old-limit'])
        self.assertTrue(got[0]['why'].startswith('RuntimeError: boom '))
        self.assertLessEqual(len(got[0]['why']), 300)


class SeenForTest(T.Base if hasattr(T, 'Base') else T.DeliverBase):
    def test_first_sighting_then_time_then_a_break(self):
        with mock.patch.object(bus.time, 'time', lambda: 1000.0):
            self.assertEqual(bus.seen_for('t', 'a'), 0)
        with mock.patch.object(bus.time, 'time', lambda: 1200.0):
            self.assertEqual(bus.seen_for('t', 'a'), 200)
            self.assertEqual(bus.seen_for('t', 'b'), 0)
        with mock.patch.object(bus.time, 'time', lambda: 1900.0):  # not seen for longer than the gap: a new count
            self.assertEqual(bus.seen_for('t', 'a'), 0)
        with open(os.path.join(bus.state_dir(), 't.json'), 'w') as fh:
            fh.write('{"a": ["x", "y"], "b": 3}')  # a bad file: a new count, no error
        self.assertEqual(bus.seen_for('t', 'a'), 0)


class EmptyBoxIdleTest(unittest.TestCase):
    def test_views(self):
        box = f"{RULE}\n❯ \n{RULE}\n{STATUS}"
        self.assertTrue(bus.empty_box_idle("  ⏺ Listo.\n\n" + box))
        self.assertTrue(bus.empty_box_idle(IDLE))
        for bad in (IDLE.replace('❯ \n', '❯ hola\n'), MENU, DIALOG, SHELL, '', None,
                    "  ⏺ Trabajo…\n  esc to interrupt\n" + box, f"{RULE}\n❯ \n  segunda línea\n{RULE}\n"):
            self.assertFalse(bus.empty_box_idle(bad), bad)


if __name__ == '__main__':
    unittest.main()
