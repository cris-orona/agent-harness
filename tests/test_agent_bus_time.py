"""agent-bus: one tolerant parser for the times sessions type (park --wait time:, followup --when). Python 3.9 safe."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402
import importlib.machinery, importlib.util, os, unittest
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "bin/agent-bus")


def load():
    loader = importlib.machinery.SourceFileLoader("agent_bus_time", PATH)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


AB = load()
NOW = datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc)
UTC_MINUS_6 = timezone(timedelta(hours=-6))


class ParseAnyTime(unittest.TestCase):
    def utc(self, raw, tz=None):
        return AB.parse_any_time(raw, tz=tz, now_=NOW).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_relative(self):
        self.assertEqual(self.utc("+3h"), "2026-12-02T21:00:00Z")
        self.assertEqual(self.utc("+90m"), "2026-12-02T19:30:00Z")
        self.assertEqual(self.utc("+2d"), "2026-12-04T18:00:00Z")
        self.assertEqual(self.utc("+23h30m"), "2026-12-03T17:30:00Z")
        self.assertEqual(self.utc("+1h2h"), "2026-12-02T21:00:00Z")  # a repeated unit adds
        self.assertEqual(self.utc("+1d1h30m"), "2026-12-03T19:30:00Z")
        self.assertEqual(self.utc("+0m"), "2026-12-02T18:00:00Z")

    def test_z_and_offsets(self):
        for raw in ("2026-12-03T16:00:00Z", "2026-12-03T16:00Z", "2026-12-03 16:00:00z", "2026-12-03T10:00:00-06:00",
                    "2026-12-03T10:00:00-0600", "2026-12-03T10:00-06", "2026-12-03T16:00:00.250Z",
                    "2026-12-03T16:00:00,5+00:00"):
            self.assertEqual(self.utc(raw)[:16], "2026-12-03T16:00", raw)

    def test_no_zone_uses_tz(self):
        self.assertEqual(self.utc("2026-12-03T10:00", tz=UTC_MINUS_6), "2026-12-03T16:00:00Z")
        self.assertEqual(self.utc("2026-12-03 10:00:30", tz=UTC_MINUS_6), "2026-12-03T16:00:30Z")

    def test_no_zone_is_local_by_default(self):
        want = datetime(2026, 12, 3, 10, 0).astimezone().astimezone(timezone.utc)
        self.assertEqual(AB.parse_time("2026-12-03T10:00"), want.strftime("%Y-%m-%dT%H:%M:%SZ"))

    def test_date_alone_is_nine(self):
        self.assertEqual(self.utc("2026-12-03", tz=UTC_MINUS_6), "2026-12-03T15:00:00Z")

    def test_hh_mm(self):
        self.assertEqual(self.utc("14:30", tz=UTC_MINUS_6), "2026-12-02T20:30:00Z")  # 12:00 in UTC-6 now: later today
        self.assertEqual(self.utc("9:00", tz=UTC_MINUS_6), "2026-12-03T15:00:00Z")  # passed: tomorrow

    def test_parse_time_format(self):
        self.assertEqual(AB.parse_time("2026-12-03T16:00:00Z"), "2026-12-03T16:00:00Z")

    def test_bad_values_name_the_forms(self):
        for raw in ("tomorrow 9am", "", "2026-13-40", "2026-12-02T19:37:", "soon"):
            with self.assertRaises(ValueError) as cm:
                AB.parse_any_time(raw, now_=NOW)
            self.assertIn("Accepted forms", str(cm.exception))
            self.assertIn("+3h", str(cm.exception))
            self.assertIn("2026-12-03T10:00", str(cm.exception))
            self.assertNotIn("isoformat", str(cm.exception))

    def test_parse_wait_time(self):
        self.assertEqual(AB.parse_wait("time:2026-12-03T16:00:00Z"), ("time", "2026-12-03T16:00:00Z"))


if __name__ == "__main__":
    unittest.main()
