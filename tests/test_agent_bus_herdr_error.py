"""herdr() keeps the reason of a failed call, and a failed `tab create` reports it."""
import os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(__file__))
import _isolate  # noqa: F401,E402  (role local, temp bus.db)
import importlib.machinery, importlib.util  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest import mock  # noqa: E402

PATH = Path(__file__).resolve().parents[1] / 'bin/agent-bus'
loader = importlib.machinery.SourceFileLoader('agent_bus_herdr', str(PATH))
spec = importlib.util.spec_from_loader('agent_bus_herdr', loader)
bus = importlib.util.module_from_spec(spec)
loader.exec_module(bus)


class HerdrError(unittest.TestCase):
    def fake_bin(self, body):
        d = tempfile.mkdtemp()
        p = os.path.join(d, 'herdr')
        with open(p, 'w') as f:
            f.write('#!/bin/sh\n' + body + '\n')
        os.chmod(p, 0o755)
        return p

    def test_missing_binary_is_named(self):
        with mock.patch.dict(os.environ, {'HERDR_BIN': '/nonexistent/herdr'}):
            self.assertEqual(bus.herdr_json('tab', 'create'), {})
        msg = bus.tab_create_failed()
        self.assertTrue(msg.startswith('herdr tab create failed'))
        self.assertIn('no herdr at /nonexistent/herdr', msg)
        self.assertTrue(any(msg.startswith(p) for p in bus.FRESH_CERTAIN_FAIL))

    def test_nonzero_exit_keeps_stderr(self):
        exe = self.fake_bin('echo "workspace w9 not found" >&2; exit 3')
        with mock.patch.dict(os.environ, {'HERDR_BIN': exe}):
            self.assertEqual(bus.herdr_json('tab', 'create'), {})
        self.assertEqual(bus.tab_create_failed(), 'herdr tab create failed (exit 3: workspace w9 not found)')

    def test_success_clears_the_old_reason(self):
        with mock.patch.dict(os.environ, {'HERDR_BIN': '/nonexistent/herdr'}):
            bus.herdr_json('tab', 'create')
        exe = self.fake_bin('echo \'{"result": {"tab": {"tab_id": "w1:t1"}}}\'')
        with mock.patch.dict(os.environ, {'HERDR_BIN': exe}):
            self.assertEqual(bus.herdr_json('tab', 'create')['tab']['tab_id'], 'w1:t1')
        self.assertEqual(bus.tab_create_failed(), 'herdr tab create failed')


if __name__ == '__main__':
    unittest.main()
