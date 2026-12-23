"""harness-alarm: channel order and what counts as sent, with fake push, ssh, osascript and a local Slack API."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402
import http.server, json, subprocess, tempfile, threading, time, unittest
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / 'bin/harness-alarm'


def script(path, body):
    Path(path).write_text('#!/bin/sh\n' + body + '\n')
    os.chmod(path, 0o755)
    return str(path)


class AlarmTest(unittest.TestCase):
    def setUp(self):
        d = self.d = tempfile.mkdtemp(prefix='alarm-')
        self.posts = []
        self.slack_ok = True
        test = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                test.posts.append((self.headers.get('Authorization'), body))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({'ok': test.slack_ok}).encode())

            def log_message(self, *a):
                pass

        self.srv = http.server.HTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.shutdown)
        self.token = os.path.join(d, 'bot-token')
        Path(self.token).write_text('xoxb-test\n')
        os.chmod(self.token, 0o600)
        self.env = dict(os.environ, HARNESS_ALARM='1', AGENT_BUS_ROLE='server',
                        HARNESS_ALARM_STATE_DIR=os.path.join(d, 'state'),
                        HARNESS_ALARM_SLACK_TOKEN_FILE=self.token, HARNESS_ALARM_SLACK_CHANNEL='D123',
                        HARNESS_ALARM_SLACK_URL='http://127.0.0.1:%d/api/chat.postMessage' % self.srv.server_port,
                        HARNESS_ALARM_OSASCRIPT=script(os.path.join(d, 'osa'), 'echo osa >> %s/osa.log' % d),
                        HARNESS_ALARM_PUSH_CWD=d)
        self.set_push(0)
        self.env['HARNESS_ALARM_SSH_CMD'] = script(os.path.join(d, 'ssh'), 'exit 255')

    def set_push(self, rc):
        self.env['HARNESS_ALARM_PUSH_CMD'] = script(os.path.join(self.d, 'push'), 'exit %d' % rc)

    def alarm(self, key='k1'):
        p = subprocess.run([sys.executable, str(BIN), '--key', key, '--title', 'T', '--text', 'X'],
                           env=self.env, capture_output=True, text=True, timeout=30)
        return p.returncode, p.stdout.strip()

    def osa_calls(self):
        try:
            return len(open(os.path.join(self.d, 'osa.log')).readlines())
        except OSError:
            return 0

    def test_log_only_writes_history_and_uses_no_channel(self):
        self.set_push(1)  # a channel would fail; none must run
        for _ in range(2):  # no quiet time: every call is one history line
            p = subprocess.run([sys.executable, str(BIN), '--log-only', '--key', 'q1', '--title', 'T', '--text', 'X'],
                               env=self.env, capture_output=True, text=True, timeout=30)
            self.assertEqual((p.returncode, p.stdout.strip()), (0, 'logged'))
        rows = [json.loads(l) for l in open(os.path.join(self.d, 'state', 'log'))]
        self.assertEqual([(r['key'], r['title'], r['text'], r['how']) for r in rows], [('q1', 'T', 'X', 'logged')] * 2)
        self.assertEqual((self.posts, self.osa_calls()), ([], 0))
        self.assertEqual(self.alarm('q1'), (0, 'slack'))  # a logged line starts no quiet time for the key

    def wait_for(self, path, seconds=3.0):
        """The ssh forward runs detached: poll for what the fake ssh wrote."""
        end = time.time() + seconds
        while time.time() < end:
            if os.path.exists(path) and os.path.getsize(path):
                time.sleep(0.05)
                return open(path).read()
            time.sleep(0.05)
        return open(path).read() if os.path.exists(path) else ''

    def test_log_only_on_the_laptop_also_reaches_the_server_history(self):
        self.env['AGENT_BUS_ROLE'] = 'local'
        self.env['HARNESS_ALARM_SSH_CMD'] = script(os.path.join(self.d, 'ssh'), 'echo "$@" >> %s/ssh.log' % self.d)
        p = subprocess.run([sys.executable, str(BIN), '--log-only', '--key', 'q2', '--title', 'T', '--text', 'X Y'],
                           env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, 'logged'))
        sent = self.wait_for(os.path.join(self.d, 'ssh.log'))
        self.assertIn('harness-alarm --log-only --key q2 --title T --text', sent)   # the server writes its own line
        self.assertIn('how', open(os.path.join(self.d, 'state', 'log')).read())      # and the local line stays
        self.assertEqual((self.posts, self.osa_calls()), ([], 0))                     # no card, no screen notice

    def test_log_only_forward_passes_hostile_text_as_data(self):
        self.env['AGENT_BUS_ROLE'] = 'local'
        x = os.path.join(self.d, 'X')
        self.env['HARNESS_ALARM_SSH_CMD'] = script(os.path.join(self.d, 'ssh'), 'for a in "$@"; do printf "%%s\\0" "$a"; done > %s/ssh.args' % self.d)
        text = 'it\'s "q" $(touch %s) `touch %s`; a\nb' % (x, x)
        p = subprocess.run([sys.executable, str(BIN), '--log-only', '--key', 'q4', '--title', 'T', '--text', text],
                           env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0)
        got = self.wait_for(os.path.join(self.d, 'ssh.args'))
        self.assertIn('--text', got)
        import shlex
        remote = got.split('\0')[-2]
        self.assertEqual(shlex.split(remote.split('harness-alarm', 1)[1])[-1], text)   # the text arrives as one datum
        time.sleep(0.3)
        self.assertFalse(os.path.exists(x))

    def test_log_only_on_the_server_does_not_forward(self):
        self.env['AGENT_BUS_ROLE'] = 'server'
        self.env['HARNESS_ALARM_SSH_CMD'] = script(os.path.join(self.d, 'ssh'), 'echo "$@" >> %s/ssh.log' % self.d)
        p = subprocess.run([sys.executable, str(BIN), '--log-only', '--key', 'q5', '--title', 'T'],
                           env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, 'logged'))
        time.sleep(0.5)
        self.assertFalse(os.path.exists(os.path.join(self.d, 'ssh.log')))

    def test_log_only_does_not_wait_for_a_slow_ssh(self):
        self.env['AGENT_BUS_ROLE'] = 'local'
        self.env['HARNESS_ALARM_SSH_CMD'] = script(os.path.join(self.d, 'ssh'), 'sleep 5')
        t0 = time.time()
        p = subprocess.run([sys.executable, str(BIN), '--log-only', '--key', 'q6', '--title', 'T'],
                           env=self.env, capture_output=True, text=True, timeout=30)
        self.assertLess(time.time() - t0, 2)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, 'logged'))

    def test_log_only_on_the_laptop_survives_a_dead_server(self):
        self.env['AGENT_BUS_ROLE'] = 'local'                       # setUp's ssh stub exits 255
        p = subprocess.run([sys.executable, str(BIN), '--log-only', '--key', 'q3', '--title', 'T'],
                           env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, 'logged'))

    def test_server_push_first(self):
        self.assertEqual(self.alarm(), (0, 'push'))
        self.assertEqual(self.posts, [])

    def test_server_slack_when_push_fails(self):
        self.set_push(1)
        self.assertEqual(self.alarm(), (0, 'slack'))
        auth, body = self.posts[0]
        self.assertEqual(auth, 'Bearer xoxb-test')
        self.assertEqual(body['channel'], 'D123')
        self.assertIn('T', body['text'])

    def test_server_osascript_alone_is_not_sent(self):
        self.set_push(1)
        self.slack_ok = False
        self.assertEqual(self.alarm(), (1, 'failed'))
        self.assertEqual(self.osa_calls(), 1)
        # not in its quiet time: the next call tries every channel again
        self.slack_ok = True
        self.assertEqual(self.alarm(), (0, 'slack'))

    def test_token_file_open_to_others_is_not_used(self):
        self.set_push(1)
        os.chmod(self.token, 0o644)
        self.assertEqual(self.alarm(), (1, 'failed'))
        self.assertEqual(self.posts, [])

    def test_quiet_time_after_a_send(self):
        self.assertEqual(self.alarm(), (0, 'push'))
        self.assertEqual(self.alarm(), (0, 'suppressed'))
        self.assertEqual(self.alarm('k2'), (0, 'push'))

    def test_laptop_ssh_down_osascript_counts(self):
        self.env['AGENT_BUS_ROLE'] = 'client'
        self.assertEqual(self.alarm(), (0, 'osascript'))
        self.assertEqual(self.posts, [])

    def test_laptop_ssh_ok(self):
        self.env['AGENT_BUS_ROLE'] = 'client'
        self.env['HARNESS_ALARM_SSH_CMD'] = script(os.path.join(self.d, 'ssh'), 'exit 0')
        self.assertEqual(self.alarm(), (0, 'ssh'))
        self.assertEqual(self.osa_calls(), 0)

    def test_no_push_command_and_no_slack_setup_skips_both(self):
        env = dict(self.env, AGENT_BUS_ROLE='server')
        del env['HARNESS_ALARM_PUSH_CMD']
        del env['HARNESS_ALARM_SLACK_CHANNEL']
        env['HOME'] = self.d  # no ~/.config/harness-alarm/slack-channel here
        p = subprocess.run([sys.executable, str(BIN), '--key', 'k9', '--title', 'T'], env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, p.stdout.strip()), (1, 'failed'))
        self.assertEqual(self.posts, [])

    def test_laptop_ssh_host_comes_from_the_server_host_setting(self):
        self.env['AGENT_BUS_ROLE'] = 'client'
        self.env['AGENT_BUS_SERVER_HOST'] = 'my-host'
        del self.env['HARNESS_ALARM_SSH_CMD']
        self.env['PATH'] = self.d + os.pathsep + self.env['PATH']
        script(os.path.join(self.d, 'ssh'), 'echo "$@" >> %s/ssh.log\nexit 0' % self.d)
        self.assertEqual(self.alarm(), (0, 'ssh'))
        self.assertIn('my-host', open(os.path.join(self.d, 'ssh.log')).read())

    # ---- the tag, --clear and --repeat-min

    def push_log(self, rc=0, body=''):
        """A push command that writes its arguments, one line for each call."""
        log = os.path.join(self.d, 'push.log')
        self.env['HARNESS_ALARM_PUSH_CMD'] = script(os.path.join(self.d, 'push'), 'echo "$@" >> %s\n%s\nexit %d' % (log, body, rc))
        return lambda: open(log).read().splitlines() if os.path.exists(log) else []

    def run_bin(self, *args):
        p = subprocess.run([sys.executable, str(BIN), *args], env=self.env, capture_output=True, text=True, timeout=30)
        return p.returncode, p.stdout.strip()

    def clear(self, key='k1'):
        return self.run_bin('--clear', '--key', key, '--title', 'Ya volvió', '--text', 'X')

    def test_the_push_has_the_key_as_its_tag(self):
        calls = self.push_log()
        self.alarm('watchdog:desk')
        self.assertEqual(len(calls()), 1)
        self.assertIn('--tag watchdog:desk', calls()[0])

    def test_a_push_that_failed_is_not_sent_twice(self):
        calls = self.push_log(rc=1)
        self.assertEqual(self.alarm(), (0, 'slack'))
        self.assertEqual(len(calls()), 1)

    def test_clear_sends_one_notice_only_after_an_alarm(self):
        calls = self.push_log()
        self.assertEqual(self.clear(), (0, 'none'))                 # it never rang
        self.assertEqual(calls(), [])
        self.alarm()
        self.assertEqual(self.clear(), (0, 'push'))
        self.assertIn('--tag k1', calls()[1])                      
        self.assertEqual(self.clear(), (0, 'none'))
        self.assertEqual(len(calls()), 2)
        self.assertEqual(self.alarm(), (0, 'suppressed'))            # it flaps: the limit holds across the clear
        self.assertEqual(self.clear(), (0, 'none'))                  # and nothing rang, so nothing is «back»
        self.age(31)
        self.assertEqual(self.alarm(), (0, 'push'))                  # a new episode does not wait for --repeat-min
        self.assertEqual(self.clear(), (0, 'push'))

    def age(self, minutes, key='k1'):
        """Move the last ring of a key into the past."""
        p = os.path.join(self.d, 'state', 'state.json')
        st = json.load(open(p))
        st[key]['at'] -= minutes * 60
        json.dump(st, open(p, 'w'))

    def test_end_is_silent_and_the_next_stop_rings_after_30_min(self):
        calls = self.push_log()
        self.assertEqual(self.run_bin('--end', '--key', 'k1'), (0, 'none'))
        self.alarm()
        self.assertEqual(self.run_bin('--end', '--key', 'k1'), (0, 'end'))
        self.assertEqual(len(calls()), 1)
        self.assertEqual(self.alarm(), (0, 'suppressed'))
        self.age(31)
        self.assertEqual(self.alarm(), (0, 'push'))
        self.age(31)
        self.assertEqual(self.alarm(), (0, 'suppressed'))            # the same episode: the whole --repeat-min

    def test_a_state_file_of_the_old_format(self):
        os.makedirs(os.path.join(self.d, 'state'))
        json.dump({'k1': time.time() - 600, 'k2': time.time() - 7200}, open(os.path.join(self.d, 'state', 'state.json'), 'w'))
        self.assertEqual(self.alarm('k1'), (0, 'suppressed'))
        self.assertEqual(self.alarm('k2'), (0, 'push'))
        self.assertEqual(self.clear('k1'), (0, 'push'))

    def test_two_alarms_at_once_send_one_push_and_lose_no_key(self):
        calls = self.push_log(body='sleep 1')
        ps = [subprocess.Popen([sys.executable, str(BIN), '--key', k, '--title', 'T'], env=self.env,
                               stdout=subprocess.DEVNULL) for k in ['same'] * 3 + ['a', 'b', 'c', 'd']]
        self.assertEqual({p.wait(timeout=30) for p in ps}, {0})
        self.assertEqual(sorted(l.split('--tag ')[1] for l in calls()), ['a', 'b', 'c', 'd', 'same'])
        self.assertEqual(set(json.load(open(os.path.join(self.d, 'state', 'state.json')))), {'same', 'a', 'b', 'c', 'd'})

    def test_the_steps_fit_in_the_60_s_of_the_callers(self):
        import importlib.machinery, importlib.util
        l = importlib.machinery.SourceFileLoader('harness_alarm_bin', str(BIN))
        m = importlib.util.module_from_spec(importlib.util.spec_from_loader(l.name, l))
        l.exec_module(m)
        self.assertLess(m.PUSH_S + m.SLACK_S + m.SCREEN_S, 60)
        self.assertLess(m.SSH_S + m.SCREEN_S, 60)
        self.assertGreaterEqual(m.SSH_S, m.PUSH_S + m.SLACK_S + m.SCREEN_S)

    def test_the_laptop_records_no_ring_that_the_server_held_back(self):
        self.env['AGENT_BUS_ROLE'] = 'client'
        self.env['HARNESS_ALARM_SSH_CMD'] = script(os.path.join(self.d, 'ssh'), 'echo suppressed')
        self.assertEqual(self.alarm(), (0, 'suppressed'))
        self.env['HARNESS_ALARM_SSH_CMD'] = script(os.path.join(self.d, 'ssh'), 'echo push')
        self.assertEqual(self.alarm(), (0, 'ssh'))                   # so the next look rings
        self.assertEqual(self.osa_calls(), 0)

    def test_a_clear_that_failed_is_tried_again(self):
        self.alarm()
        self.set_push(1)
        self.slack_ok = False
        self.assertEqual(self.clear()[0], 1)
        self.set_push(0)
        self.assertEqual(self.clear(), (0, 'push'))

    def test_clear_on_the_laptop_goes_to_the_server(self):
        self.env['AGENT_BUS_ROLE'] = 'client'
        self.env['HARNESS_ALARM_SSH_CMD'] = script(os.path.join(self.d, 'ssh'), 'echo "$@" >> %s/ssh.log' % self.d)
        self.assertEqual(self.alarm()[0], 0)
        self.assertEqual(self.clear()[0], 0)
        last = open(os.path.join(self.d, 'ssh.log')).read().splitlines()[-1]
        self.assertIn('--clear', last)
        self.assertEqual(self.osa_calls(), 0)

    def test_clear_on_the_laptop_with_no_server(self):
        self.env['AGENT_BUS_ROLE'] = 'client'                        # setUp's ssh stub exits 255
        self.assertEqual(self.alarm(), (0, 'osascript'))
        self.assertEqual(self.clear()[0], 0)
        self.assertEqual(self.osa_calls(), 2)

    def test_a_held_push_records_nothing_and_uses_no_other_channel(self):
        calls = self.push_log(rc=3)
        for _ in range(2):                                           # the next look tries again
            self.assertEqual(self.alarm(), (3, 'held'))
        self.assertEqual((len(calls()), self.posts, self.osa_calls()), (2, [], 0))
        self.push_log()
        self.assertEqual(self.alarm(), (0, 'push'))
        self.push_log(rc=3)
        self.assertEqual(self.clear(), (3, 'held'))
        self.push_log()
        self.assertEqual(self.clear(), (0, 'push'))

    def test_the_laptop_treats_held_the_same_way(self):
        self.env['AGENT_BUS_ROLE'] = 'client'
        self.env['HARNESS_ALARM_SSH_CMD'] = script(os.path.join(self.d, 'ssh'), 'echo held; exit 3')
        self.assertEqual(self.alarm(), (3, 'held'))
        self.assertEqual(self.osa_calls(), 0)
        self.env['HARNESS_ALARM_SSH_CMD'] = script(os.path.join(self.d, 'ssh'), 'echo push')
        self.assertEqual(self.alarm(), (0, 'ssh'))

    def test_a_push_knows_that_this_command_started_it(self):
        self.env['HARNESS_ALARM_PUSH_CMD'] = script(os.path.join(self.d, 'push'), '[ "$HARNESS_ALARM_CHILD" = 1 ]')
        self.assertEqual(self.alarm(), (0, 'push'))

    def test_a_second_call_during_a_slow_push_that_fails_leaves_the_key_free(self):
        calls = self.push_log(rc=1, body='sleep 1')
        self.slack_ok = False
        p = subprocess.Popen([sys.executable, str(BIN), '--key', 'k1', '--title', 'T'], env=self.env, stdout=subprocess.DEVNULL)
        self.wait_for(os.path.join(self.d, 'push.log'))
        self.assertEqual(self.alarm(), (0, 'suppressed'))
        self.assertEqual(p.wait(timeout=30), 1)
        self.assertEqual(len(calls()), 1)
        self.push_log()
        self.assertEqual(self.alarm(), (0, 'push'))

    def test_off(self):
        self.env['HARNESS_ALARM'] = '0'
        self.assertEqual(self.alarm(), (0, 'off'))


if __name__ == '__main__':
    unittest.main()
