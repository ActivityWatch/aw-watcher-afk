import platform
import unittest
from unittest.mock import patch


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
        self.assertEqual(table[os.getpid()].uid, os.getuid())

    def test_probe_returns_a_bool_or_fails_loudly(self):
        from aw_watcher_afk import macos

        from AppKit import NSWorkspace

        if NSWorkspace.sharedWorkspace().frontmostApplication() is None:
            self.skipTest("No frontmost application in this macOS session")
        # Do not swallow AttributeError from a broken native binding.
        with patch.object(macos, "_on_console", return_value=True):
            self.assertIsInstance(macos.frontmost_app_keeps_display_awake(), bool)

    def test_copy_output_is_marked_cfretained(self):
        from aw_watcher_afk.macos import _assertions_function

        metadata = _assertions_function().__metadata__()
        self.assertTrue(metadata["arguments"][0]["already_cfretained"])


if __name__ == "__main__":
    unittest.main()
