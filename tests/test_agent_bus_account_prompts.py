"""agent-bus: Claude Code 2.1.337 prompts. The «another account» dialog, and the scan for a session that sits idle
at the usage limit of an old login (old_limit_view, old_limit_sweep)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import json, unittest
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

    def test_menu_gets_escape_and_no_event(self):
        self.screens['task-wa'] = MENU
        bus.old_limit_sweep(self.c)
        self.assertEqual(self.keys, ['Escape'])
        self.assertEqual(self.refused(), [])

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


if __name__ == '__main__':
    unittest.main()
