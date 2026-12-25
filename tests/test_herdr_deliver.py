"""herdr-deliver: mock the shell; no herdr, no ssh."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402  (role local, temp bus.db)
import importlib.machinery
import importlib.util
import shlex
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

PATH = Path(__file__).resolve().parents[1] / 'bin/herdr-deliver'
loader = importlib.machinery.SourceFileLoader('herdr_deliver', str(PATH))
spec = importlib.util.spec_from_loader('herdr_deliver', loader)
hd = importlib.util.module_from_spec(spec)
loader.exec_module(hd)

R = '─' * 20


def screen(box, dim=''):
    return f"output\n{R}\n❯ {box}{dim}\n{R}\n  ? for shortcuts\n"


class Fake:
    """Replace hd.sh. `reads` is a list of screens; the last one repeats. `on_enter` maps the Enter count to a screen."""

    def __init__(self, reads):
        self.reads, self.calls, self.enters = list(reads), [], 0
        self.after_enter = None

    def __call__(self, cmd, timeout=40):
        self.calls.append(cmd)
        joined = ' '.join(cmd)
        if 'send-keys' in joined and joined.rstrip("'\"").endswith('Enter'):
            self.enters += 1
            if self.after_enter:
                self.reads = [self.after_enter(self.enters)]
            return 0, ''
        if 'read' in cmd or 'capture-pane' in joined:
            return 0, self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
        return 0, ''


class DeliverTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        p = mock.patch.object(hd, 'HOME', tmp.name)  # never the real folder of long texts
        p.start()
        self.addCleanup(p.stop)

    def run_it(self, fake, argv):
        with mock.patch.object(hd, 'sh', fake), mock.patch.object(hd.time, 'sleep', lambda s: None), \
             mock.patch.object(hd.time, 'monotonic', iter(range(0, 10000)).__next__):
            return hd.main(argv)

    def test_success_first_try(self):
        f = Fake([screen(''), screen('hello world'), screen('hello world')])
        f.after_enter = lambda n: screen('')
        self.assertEqual(self.run_it(f, ['w1:p1', 'hello world']), 0)
        self.assertEqual(f.enters, 1)
        self.assertIn([hd.HERDR, 'pane', 'send-text', 'w1:p1', 'hello world'], f.calls)

    def test_dim_suggestion_counts_as_empty(self):
        f = Fake([screen('hello'), ])
        f.reads = [screen(''), screen('hello')]
        f.after_enter = lambda n: screen('', dim='\x1b[2msuggested next\x1b[0m')
        self.assertEqual(self.run_it(f, ['w1:p1', 'hello']), 0)

    def test_enter_retry_when_text_remains(self):
        f = Fake([screen(''), screen('hello there')])
        f.after_enter = lambda n: screen('hello there') if n < 2 else screen('')
        self.assertEqual(self.run_it(f, ['w1:p1', 'hello there']), 0)
        self.assertEqual(f.enters, 2)

    def test_a_menu_that_opens_after_the_text_gets_no_enter(self):
        menu = ("  You've reached your Fable limit\n  ❯ Switch to Opus 5.5 and continue\n    Continue with Fable 5.2\n"
                "  Enter to confirm · Esc to cancel\n\n\n")
        permission = f"{R}\n Bash command\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n Esc to cancel · Tab to amend\n"
        for raw in (menu, permission):
            for argv in (['w1:p1', 'hello'], ['--tmux', 't1', 'hello']):
                f = Fake([screen(''), raw])
                self.assertEqual(self.run_it(f, argv), 5)
                self.assertEqual(f.enters, 0)
        f = Fake([screen(''), screen('hello')])         # it opens after the first Enter, which left the text there
        f.reads = [screen('')] + [screen('hello')] * 2
        f.after_enter = lambda n: screen('hello')
        with mock.patch.object(hd, 'menu_open', side_effect=[False, True]):
            self.assertEqual(self.run_it(f, ['w1:p1', 'hello']), 4)
        self.assertEqual(f.enters, 1)

    def test_a_message_that_quotes_a_menu_hint_is_sent(self):
        f = Fake([screen(''), screen('Enter to confirm · Esc to cancel')])
        f.after_enter = lambda n: screen('')
        self.assertEqual(self.run_it(f, ['w1:p1', 'Enter to confirm · Esc to cancel']), 0)

    def test_owner_typing_returns_3_and_types_nothing(self):
        f = Fake([screen('half a sentence')])
        self.assertEqual(self.run_it(f, ['w1:p1', 'hello']), 3)
        self.assertEqual([c for c in f.calls if 'send-text' in c or 'send-keys' in c], [])

    def test_gives_up_with_4_after_three_tries(self):
        f = Fake([screen(''), screen('stuck text')])
        f.after_enter = lambda n: screen('stuck text')
        self.assertEqual(self.run_it(f, ['w1:p1', 'stuck text']), 4)
        self.assertEqual(f.enters, 3)
        self.assertFalse(any('clear' in ' '.join(c) for c in f.calls))

    def test_pasted_text_marker_counts_as_shown(self):
        self.assertTrue(hd.shows_text('[Pasted text #1 +20 lines]', 'a very long message'))

    def test_text_from_stdin(self):
        f = Fake([screen(''), screen('from stdin')])
        f.after_enter = lambda n: screen('')
        with mock.patch.object(hd.sys, 'stdin', mock.Mock(read=lambda: 'from stdin\n')):
            self.assertEqual(self.run_it(f, ['w1:p1', '-']), 0)
        self.assertIn([hd.HERDR, 'pane', 'send-text', 'w1:p1', 'from stdin'], f.calls)

    def test_tmux_builds_quoted_commands(self):
        f = Fake([screen(''), screen("it's ok")])
        f.after_enter = lambda n: screen('')
        self.assertEqual(self.run_it(f, ['--tmux', 'task-w1', "it's ok"]), 0)
        cmds = [c[-1] for c in f.calls if c[0] == 'ssh']
        self.assertTrue(all(c.startswith('tmux ') for c in cmds))
        self.assertIn("tmux send-keys -t '=task-w1:' -l -- 'it'\"'\"'s ok'", cmds)
        self.assertIn("tmux send-keys -t '=task-w1:' Enter", cmds)
        self.assertIn("tmux capture-pane -p -e -t '=task-w1:'", cmds)
        self.assertEqual(f.calls[0][:5], ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8'])

    def test_tmux_runs_locally_on_the_bus_server(self):
        f = Fake([screen(''), screen("hola")])
        f.after_enter = lambda n: screen('')
        with mock.patch.dict(hd.os.environ, {'AGENT_BUS_ROLE': 'server'}):
            self.assertEqual(self.run_it(f, ['--tmux', 'task-w1', 'hola']), 0)
        self.assertTrue(f.calls)
        self.assertTrue(all(c[:2] == ['/bin/sh', '-c'] for c in f.calls))
        self.assertIn("tmux send-keys -t '=task-w1:' Enter", [c[-1] for c in f.calls])
        self.assertFalse(any(c[0] == 'ssh' for c in f.calls))

    def test_usage_error(self):
        self.assertEqual(hd.main(['only-one']), 2)




class Box:
    """A simulated Claude Code box: send-text appends, C-u clears, Enter submits."""

    def __init__(self, text, change_on_read=None):
        self.text, self.sent, self.calls, self.reads = text, [], [], 0
        self.change_on_read = change_on_read  # (n, new text): the owner types on read n

    def __call__(self, cmd, timeout=40):
        self.calls.append(cmd)
        if cmd[1:3] == ['pane', 'read']:
            self.reads += 1
            if self.change_on_read and self.reads == self.change_on_read[0]:
                self.text = self.change_on_read[1]
            return 0, screen(self.text)
        if cmd[1:3] == ['pane', 'send-text']:
            self.text += cmd[4]
        elif cmd[1:3] == ['pane', 'send-keys']:
            k = cmd[4]
            if k == 'C-u':
                self.text = ''
            elif k == 'Enter' and self.text:
                self.sent.append(self.text)
                self.text = ''
        return 0, ''


class StashTest(DeliverTest):
    def test_still_draft_is_set_aside_and_typed_back(self):
        b = Box('2')
        self.assertEqual(self.run_it(b, ['--stash', 'w1:p1', 'hello']), 0)
        self.assertEqual(b.sent, ['hello'])
        self.assertEqual(b.text, '2')  # the draft is back, not submitted

    def test_without_stash_a_draft_still_blocks(self):
        b = Box('2')
        self.assertEqual(self.run_it(b, ['w1:p1', 'hello']), 3)
        self.assertEqual((b.sent, b.text), ([], '2'))

    def test_owner_typing_now_is_not_touched(self):
        b = Box('half a', change_on_read=(2, 'half a sentence'))
        self.assertEqual(self.run_it(b, ['--stash', 'w1:p1', 'hello']), 3)
        self.assertEqual((b.sent, b.text), ([], 'half a sentence'))

    def test_a_paste_or_an_image_is_not_moved(self):  # typed back it is only the label
        for box in ('[Pasted text #1 +6 lines]', 'look [Image #2]'):
            b = Box(box)
            self.assertEqual(self.run_it(b, ['--stash', 'w1:p1', 'hello']), 3)
            self.assertEqual((b.sent, b.text), ([], box))

    def test_long_draft_is_not_moved(self):
        b = Box('x' * (hd.STASH_MAX + 1))
        self.assertEqual(self.run_it(b, ['--stash', 'w1:p1', 'hello']), 3)
        self.assertEqual(b.sent, [])


class LongTextTest(DeliverTest):
    """Real /bin/sh for the file, in a temp home. A simulated box for the rest."""

    def setUp(self):
        super().setUp()
        self.rcs = {}  # 'file', 'text' or 'enter': the exit code of that call

    def text(self, n):
        return ('ñandú 🚚 «ok»\n' * (n // 12 + 1))[:n - 1] + '.'

    def send(self, text, tmux=False, box='', stash=False):
        self.box, self.files, self.typed, self.enters, self.cmds = box, [], [], 0, []

        def sh(cmd, timeout=40, stdin=None):
            line = cmd[-1] if tmux else ' '.join(cmd)
            self.cmds.append(line)
            if stdin is not None:
                self.files.append(cmd[0])
                if self.rcs.get('file'):
                    return self.rcs['file'], ''
                if self.rcs.get('cut'):  # ssh dropped: `cat` gets an early end of input
                    stdin = stdin[:-10]
                return subprocess.run(['/bin/sh', '-c', cmd[-1]], input=stdin, timeout=10,
                                      env={'HOME': str(self.home), 'PATH': '/usr/bin:/bin'}).returncode, ''
            if 'capture-pane' in line or 'read' in cmd:
                return 0, screen(self.box)
            if line.endswith('Enter'):
                self.enters += 1
                if not self.rcs.get('enter'):
                    self.box = ''
                return self.rcs.get('enter', 0), ''
            if self.rcs.get('text'):
                return self.rcs['text'], ''
            self.typed.append(shlex.split(line)[-1] if tmux else cmd[-1])
            self.box = self.typed[-1].replace('\n', ' ')
            return self.rcs.get('late', 0), ''
        return self.run_it(sh, ['--stash'] * stash + (['--tmux', 't1', text] if tmux else ['w1:p1', text]))

    def long_files(self):
        return sorted((self.home / hd.LONG_DIR).glob('*'))

    def test_up_to_4000_characters_is_one_call_with_the_text(self):
        for tmux in (False, True):
            for n in (3999, 4000):
                t = self.text(n)
                self.assertEqual(self.send(t, tmux), 0)
                self.assertEqual((self.typed, self.enters, self.files), ([t], 1, []))

    def test_a_longer_text_goes_to_a_file_and_one_line_is_typed(self):
        for tmux, where in ((False, '/bin/sh'), (True, 'ssh')):
            for n in (4001, 10000):
                t = self.text(n)
                self.assertEqual(self.send(t, tmux), 0)
                self.assertEqual((len(self.typed), self.enters, self.files), (1, 1, [where]))
                f = self.long_files()[-1]
                self.assertEqual(self.typed[0], f'[Message of {n:,} characters, too long to type here. Read the whole '
                                 f'file before you act: cat ~/{hd.LONG_DIR}/{f.name}]')
                self.assertEqual(f.read_bytes(), t.encode())
                self.assertEqual(f.stat().st_mode & 0o777, 0o600)
                self.assertEqual(f.parent.stat().st_mode & 0o777, 0o700)
                self.assertFalse(any('ñandú' in c for c in self.cmds))  # never in a command line
                f.unlink()

    def test_the_file_cannot_be_written(self):
        self.rcs = {'file': 1}
        self.assertEqual(self.send(self.text(5000)), 5)
        self.assertEqual((self.typed, self.enters), ([], 0))

    def test_a_cut_write_leaves_no_file(self):
        self.rcs = {'cut': True}
        for tmux in (False, True):
            self.assertEqual(self.send(self.text(5000), tmux), 5)
            self.assertEqual((self.typed, self.enters, self.long_files()), ([], 0, []))

    def test_text_that_arrived_late_is_only_submitted(self):
        for t in ('hello there;', self.text(5000) + '\n'):  # the text, or the pointer line
            for stash in (False, True):
                self.rcs = {'late': 1}
                self.assertEqual(self.send(t), 5)
                self.assertEqual((len(self.typed), self.enters), (1, 0))
                left, self.rcs = self.box, {}
                self.assertTrue(left)
                self.assertEqual(self.send(t, box=left, stash=stash), 0)
                self.assertEqual((self.typed, self.files, self.enters, self.box), ([], [], 1, ''))

    def test_a_box_that_is_not_exactly_our_text_is_the_owners(self):
        self.send(self.text(5000))
        line = self.typed[0]
        for t, box in (('hello there', 'hello there you'), (self.text(5000), line + ' you'),
                       (self.text(5000)[:-1] + '!', line)):  # the same length, another hash
            self.assertEqual(self.send(t, box=box), 3)
            self.assertEqual((self.typed, self.files, self.enters, self.box), ([], [], 0, box))

    # What Claude Code 2.1.358 shows for a typed text over about 800 characters: 1022 bytes of it behind one placeholder.
    def collapsed(self, pastes=1):
        text = '\n'.join(f'line {i} of a message' for i in range(pastes * 48 + 15))
        cut = 1022 * pastes
        marks = ''.join(f'[Pasted text #{i + 1} +{text[1022 * i:1022 * (i + 1)].count(chr(10))} lines]'
                        for i in range(pastes))
        return text, marks, text[cut:].replace('\n', ' ')

    def test_our_collapsed_text_is_only_submitted(self):
        for pastes in (1, 3):
            text, marks, tail = self.collapsed(pastes)
            for tmux in (False, True):
                for stash in (False, True):
                    self.assertEqual(self.send(text, tmux, box=marks + tail, stash=stash), 0)
                    self.assertEqual((self.typed, self.enters, self.box), ([], 1, ''))

    def test_a_collapsed_box_that_is_not_exactly_our_text_is_the_owners(self):
        text, marks, tail = self.collapsed()
        n = int(marks.split('+')[1].split()[0])
        for box in ('wait, ' + marks + tail, marks + tail + ' and this', marks + ' and this' + tail,  # he added text
                    marks + tail[:-1], marks + tail[:60] + 'X' + tail[60:],  # he edited it
                    marks + '[Pasted text #2]' + tail, '[Pasted text #2]' + marks + tail,  # he pasted next to it
                    marks + tail + '[Pasted text #2 +3 lines]', marks + '[Image #1]' + tail,
                    f'[Pasted text #1 +{n + 1} lines]' + tail, '[Pasted text #1]' + tail,  # another paste
                    marks, marks + tail[-20:]):  # nothing, or too little, to know it by
            self.assertEqual(self.send(text, box=box), 3, box[:60])
            self.assertEqual((self.typed, self.enters, self.box), ([], 0, box))

    def test_an_occupied_box_writes_no_file(self):
        self.assertEqual(self.send(self.text(5000), box='half a sentence'), 3)
        self.assertEqual((self.typed, self.files), ([], []))

    def test_typing_fails_no_enter(self):
        self.rcs = {'text': 1}
        for n in (10, 5000):
            self.assertEqual(self.send(self.text(n)), 5)
            self.assertEqual(self.enters, 0)

    def test_every_enter_call_fails(self):
        self.rcs = {'enter': 1}
        self.assertEqual(self.send('hello'), 5)
        self.assertEqual((self.typed, self.enters), (['hello'], 3))

    def test_a_last_semicolon_is_escaped_for_tmux_only(self):
        self.send('a; b;', tmux=True)
        self.assertEqual(self.typed, ['a; b\\;'])
        self.send('a; b;')
        self.assertEqual(self.typed, ['a; b;'])

    def test_old_files_are_deleted(self):
        d = self.home / hd.LONG_DIR
        d.mkdir(parents=True)
        for name, days in (('old.txt', 15), ('new.txt', 13)):
            (d / name).write_text('x')
            os.utime(d / name, (time.time() - days * 86400,) * 2)
        self.assertEqual(self.send('hello'), 0)
        self.assertEqual([f.name for f in self.long_files()], ['new.txt'])


if __name__ == '__main__':
    unittest.main()
