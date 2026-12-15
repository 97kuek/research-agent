import logging
import unittest

from research_agent.infrastructure.slack.watchdog import ConnectionWatchdog


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class WatchdogTest(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.clock = FakeClock()
        self.exits = []
        self.dog = ConnectionWatchdog(limit=3, window=60, exit_process=lambda: self.exits.append(self.clock.now), clock=self.clock)

    def fail_times(self, times, every=10):
        for _ in range(times):
            self.dog.on_error(BrokenPipeError(32, "Broken pipe"))
            self.clock.now += every

    def test_exits_when_errors_repeat_quickly(self):
        self.fail_times(3)
        self.assertEqual(len(self.exits), 1)

    def test_ignores_scattered_errors(self):
        self.fail_times(5, every=61)
        self.assertEqual(self.exits, [])

    def test_exits_only_once(self):
        self.fail_times(6)
        self.assertEqual(len(self.exits), 1)


if __name__ == "__main__":
    unittest.main()
