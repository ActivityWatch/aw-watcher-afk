import platform
import unittest


@unittest.skipUnless(platform.system() == "Windows", "Windows-only native calls")
class WindowsProbeTests(unittest.TestCase):
    """Run the real user32 desktop calls once; the lock state is not controlled."""

    def test_input_desktop_query_answers_without_raising(self):
        from aw_watcher_afk.windows import _input_desktop_is_locked

        # The unguarded function, so a wrong ctypes binding fails here
        # instead of being turned into 'not locked'.
        locked = _input_desktop_is_locked()
        self.assertIsInstance(locked, bool)
        print(f"input desktop locked: {locked}")

    def test_session_query_answers_without_raising(self):
        from aw_watcher_afk.windows import _session_is_locked

        locked = _session_is_locked()
        self.assertIsInstance(locked, bool)
        print(f"session locked: {locked}")

    def test_is_screen_locked_answers(self):
        from aw_watcher_afk.windows import is_screen_locked

        self.assertIsInstance(is_screen_locked(), bool)


if __name__ == "__main__":
    unittest.main()
