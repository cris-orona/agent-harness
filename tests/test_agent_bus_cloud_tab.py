"""open_cloud_tab (wake_remote, handoff_spawn_remote, show_server_place): never a second ☁️ tab for one tmux session."""
import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(__file__))
import _isolate  # noqa: F401,E402  (role local, temp bus.db)
import importlib.machinery, importlib.util  # noqa: E402
from pathlib import Path  # noqa: E402

PATH = Path(__file__).resolve().parents[1] / 'bin/agent-bus'
loader = importlib.machinery.SourceFileLoader('agent_bus_cloud_tab', str(PATH))
spec = importlib.util.spec_from_loader('agent_bus_cloud_tab', loader)
bus = importlib.util.module_from_spec(spec)
loader.exec_module(bus)


class OpenCloudTabTest(unittest.TestCase):
    def setUp(self):
        self.saved = {k: getattr(bus, k) for k in ('herdr', 'work_space', 'SERVER_TASKS_STATE')}
        self.addCleanup(lambda: [setattr(bus, k, v) for k, v in self.saved.items()])
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        bus.SERVER_TASKS_STATE = os.path.join(self.tmp.name, 'server-tasks.json')
        bus.work_space = lambda create=True: 'w4'
        self.calls, self.procs, self.new_pane = [], {}, True
        self.panes = [{'pane_id': 'w4:p1', 'tab_id': 'w4:t1', 'terminal_title': 'zsh'}]

        def herdr(*a, timeout=15):
            self.calls.append(a)
            if a[:2] == ('pane', 'list'):
                res = {'panes': self.panes}
            elif a[:2] == ('tab', 'create'):
                if self.new_pane:
                    self.panes.append({'pane_id': 'w4:p9', 'tab_id': 'w4:t9'})
                res = {'tab': {'tab_id': 'w4:t9'}}
            elif a[:2] == ('pane', 'process-info'):
                argvs = self.procs.get(a[3], [['-zsh']])
                res = {'process_info': {'foreground_processes': [{'argv': v} for v in argvs]}}
            else:
                return ''
            return json.dumps({'result': res})
        bus.herdr = herdr

    def creates(self):
        return [c for c in self.calls if c[:2] == ('tab', 'create')]

    def runs(self):
        return [c for c in self.calls if c[:2] == ('pane', 'run')]

    def test_opens_a_tab_when_no_viewer_exists(self):
        self.assertEqual(bus.open_cloud_tab('☁️', 'task-w1', poll=0), ('w4:t9', 'w4:p9'))
        self.assertEqual(len(self.creates()), 1)
        self.assertEqual(self.runs(), [('pane', 'run', 'w4:p9', bus.attach_cmd('task-w1'))])

    def test_a_live_viewer_by_process_is_reused(self):
        self.panes.append({'pane_id': 'w4:p7', 'tab_id': 'w4:t7', 'terminal_title': 'ssh'})
        self.procs['w4:p7'] = [['ssh', '-t', 'server', 'tmux attach -t task-w1']]
        self.assertEqual(bus.open_cloud_tab('☁️', 'task-w1', poll=0), ('w4:t7', 'w4:p7'))
        self.assertEqual((self.creates(), self.runs()), ([], []))

    def test_a_known_viewer_in_the_retry_sleep_is_reused(self):
        self.panes.append({'pane_id': 'w4:p7', 'tab_id': 'w4:t7', 'terminal_title': 'until ssh -t -o  server ; ['})
        self.procs['w4:p7'] = [['sleep', '5']]
        with open(bus.SERVER_TASKS_STATE, 'w') as fh:
            json.dump({'cloud_panes': {'w4:p7': 'task-w1', 'w4:p99': 'task-w1'}}, fh)
        self.assertEqual(bus.open_cloud_tab('☁️', 'task-w1', poll=0), ('w4:t7', 'w4:p7'))
        self.assertEqual((self.creates(), self.runs()), ([], []))

    def test_a_dead_known_viewer_is_attached_again(self):
        self.panes.append({'pane_id': 'w4:p7', 'tab_id': 'w4:t7', 'terminal_title': 'zsh'})
        with open(bus.SERVER_TASKS_STATE, 'w') as fh:
            json.dump({'cloud_panes': {'w4:p7': 'task-w1'}}, fh)
        self.assertEqual(bus.open_cloud_tab('☁️', 'task-w1', poll=0), ('w4:t7', 'w4:p7'))
        self.assertEqual(self.creates(), [])
        self.assertIn(('pane', 'send-keys', 'w4:p7', 'C-c'), self.calls)
        self.assertEqual(self.runs(), [('pane', 'run', 'w4:p7', bus.attach_cmd('task-w1'))])

    def test_another_session_viewer_and_a_plain_shell_do_not_count(self):
        self.panes.append({'pane_id': 'w4:p7', 'tab_id': 'w4:t7', 'terminal_title': 'ssh'})
        self.procs['w4:p7'] = [['ssh', '-t', 'server', 'tmux attach -t task-w2']]
        self.assertEqual(bus.open_cloud_tab('☁️', 'task-w1', poll=0), ('w4:t9', 'w4:p9'))

    def test_a_known_pane_that_runs_a_program_of_the_owner_is_no_viewer(self):
        self.panes.append({'pane_id': 'w4:p7', 'tab_id': 'w4:t7', 'terminal_title': 'claude'})
        with open(bus.SERVER_TASKS_STATE, 'w') as fh:
            json.dump({'cloud_panes': {'w4:p7': 'task-w1'}}, fh)
        for argv in (['claude'], ['vim', 'x']):
            self.calls.clear()
            self.procs['w4:p7'] = [argv]
            self.assertEqual(bus.open_cloud_tab('☁️', 'task-w1', poll=0), ('w4:t9', 'w4:p9'), argv)
            self.assertFalse([c for c in self.calls if c[:2] in (('pane', 'send-keys'), ('pane', 'run'))
                              and c[2] == 'w4:p7'], argv)

    def test_no_pane_closes_the_empty_tab(self):
        self.new_pane = False
        self.assertEqual(bus.open_cloud_tab('☁️', 'task-w1', poll=0), (None, None))
        self.assertIn(('tab', 'close', 'w4:t9'), self.calls)


if __name__ == '__main__':
    unittest.main()
