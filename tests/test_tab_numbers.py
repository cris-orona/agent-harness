"""agent-bus tab_position: one tab number over «activas», «en espera» and the initiative workspaces."""
import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(__file__))
import _isolate  # noqa: F401,E402  (role local, temp bus.db)
import importlib.machinery, importlib.util  # noqa: E402
from pathlib import Path  # noqa: E402

PATH = Path(__file__).resolve().parents[1] / 'bin/agent-bus'
loader = importlib.machinery.SourceFileLoader('agent_bus_tab_numbers', str(PATH))
spec = importlib.util.spec_from_loader('agent_bus_tab_numbers', loader)
bus = importlib.util.module_from_spec(spec)
loader.exec_module(bus)

WORKSPACES = [{'workspace_id': 'w5', 'label': 'infra'}, {'workspace_id': 'w4', 'label': 'activas'},
              {'workspace_id': 'w6', 'label': 'en espera'}, {'workspace_id': 'w7', 'label': 'a-work'},
              {'workspace_id': 'w9', 'label': 'mi-cosa'}]

TABS = [{'tab_id': 'w5:t1', 'workspace_id': 'w5', 'label': 'router'},
        {'tab_id': 'w5:t2', 'workspace_id': 'w5', 'label': '7'},
        {'tab_id': 'w4:t1', 'workspace_id': 'w4', 'label': '1'},
        {'tab_id': 'w4:t2', 'workspace_id': 'w4', 'label': '0'},
        {'tab_id': 'w6:t1', 'workspace_id': 'w6', 'label': '☁️ 1'},
        {'tab_id': 'w6:t2', 'workspace_id': 'w6', 'label': 'notas'},
        {'tab_id': 'w7:t1', 'workspace_id': 'w7', 'label': ''},
        {'tab_id': 'w9:t1', 'workspace_id': 'w9', 'label': '4'}]


class AgentBusTabPositionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, 'server-tasks.json')
        self.write({'spaces': ['a-work']})
        saved = {k: getattr(bus, k) for k in ('herdr_json', 'SERVER_TASKS_STATE')}
        self.addCleanup(lambda: [setattr(bus, k, v) for k, v in saved.items()])
        bus.SERVER_TASKS_STATE = self.state

        def hj(*a):
            if a[:2] == ('workspace', 'list'):
                return {'workspaces': WORKSPACES}
            if a[:2] == ('tab', 'list'):
                return {'tabs': TABS}
            return {}
        bus.herdr_json = hj

    def write(self, st):
        with open(self.state, 'w') as fh:
            json.dump(st, fh)

    def test_one_counter_over_the_managed_workspaces(self):
        got = [bus.tab_position(t) for t in ('w4:t2', 'w6:t1', 'w7:t1', 'w5:t2', 'w9:t1')]
        self.assertEqual(got, ['2', '3', '5', '2', '1'])

    def test_no_state_file_shares_the_counter_only_in_activas_and_en_espera(self):
        os.remove(self.state)
        self.assertEqual(bus.tab_position('w7:t1'), '1')
        self.assertEqual(bus.tab_position('w6:t1'), '3')

    def test_unknown_tab_is_none(self):
        self.assertIsNone(bus.tab_position('w4:t99'))


if __name__ == '__main__':
    unittest.main()
