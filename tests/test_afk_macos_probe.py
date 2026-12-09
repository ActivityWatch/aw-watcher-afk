import platform
import unittest


@unittest.skipUnless(platform.system() == "Darwin", "macOS-only native bindings")
class MacOSProbeTests(unittest.TestCase):
    """Run the real IOKit/ps bindings; only the playback state is not controlled."""

    def test_assertions_by_pid_has_the_documented_shape(self):
        from aw_watcher_afk.macos import _assertions_by_pid

        assertions = _assertions_by_pid()
        self.assertIsInstance(assertions, dict)
        for pid, items in assertions.items():
            self.assertIsInstance(pid, int)
            for item in items:
                self.assertIn("AssertType", item)
                self.assertIn("AssertLevel", item)

    def test_process_table_contains_this_process(self):
        import os

        from aw_watcher_afk.macos import _process_table

        table = _process_table()
        self.assertEqual(table[os.getpid()].ppid, os.getppid())

    def test_probe_returns_a_bool_or_fails_loudly(self):
        from aw_watcher_afk.macos import frontmost_app_keeps_display_awake

        try:
            result = frontmost_app_keeps_display_awake()
        except AttributeError:
            # Headless runners can have no frontmost application.
            return
        self.assertIsInstance(result, bool)


if __name__ == "__main__":
    unittest.main()
