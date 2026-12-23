"""The phone behind harness-alarm, for the tests of its callers: they call it at every look, and it decides what rings.
Same rules as `harness-alarm` (tests/test_harness_alarm.py tests the real one)."""
import time


class Phone:
    def __init__(self):
        self.st, self.rang, self.calls, self.ok = {}, [], [], True

    def call(self, key, title='', repeat_min=None, clear=False, end=False, now=None):
        """True when harness-alarm would exit 0. `rang` gets (key, title, is a clear) of what reaches the phone."""
        now = time.time() if now is None else now
        self.calls.append((key, title, clear, end))
        at, over = self.st.get(key, (None, False))
        if clear or end:
            if at is None or over:
                return True
        elif at is not None and now - at < (30 if over else repeat_min or 60) * 60:
            return True
        if end:
            self.st[key] = (at, True)
            return True
        self.rang.append((key, title, clear))
        if self.ok:
            self.st[key] = (at, True) if clear else (now, False)
        return self.ok
