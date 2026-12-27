import platform
import unittest
from unittest.mock import patch

if platform.system() == "Darwin":
    from aw_watcher_afk import macos


@unittest.skipUnless(platform.system() == "Darwin", "macOS only")
class MacOSIdleTests(unittest.TestCase):
    def setUp(self):
        macos._warned_stale = False

    def idle(self, cg, hid, on_console=True):
        with patch.object(
            macos, "CGEventSourceSecondsSinceLastEventType", return_value=cg
        ), patch.object(macos, "_hid_idle_seconds", return_value=hid), patch.object(
            macos, "_on_console", return_value=on_console
        ):
            return macos.seconds_since_last_input()

    def test_stuck_coregraphics_counter_falls_back_to_hid_idle_time(self):
        # After a fast user switch the CG counter keeps growing although the
        # user is typing; HIDIdleTime still reflects the input.
        self.assertEqual(self.idle(cg=29495.4, hid=0.9), 0.9)

    def test_working_coregraphics_counter_is_unchanged(self):
        self.assertEqual(self.idle(cg=12.0, hid=12.3), 12.0)
        self.assertEqual(self.idle(cg=400.0, hid=400.0), 400.0)

    def test_unavailable_hid_idle_time_uses_coregraphics(self):
        self.assertEqual(self.idle(cg=42.0, hid=None), 42.0)

    def test_off_console_session_ignores_system_wide_hid_idle_time(self):
        # Another user is in front (or a remote session): HIDIdleTime would
        # reflect their input, so keep the CoreGraphics value as before.
        self.assertEqual(self.idle(cg=900.0, hid=0.5, on_console=False), 900.0)

    def test_real_hid_idle_time_is_readable(self):
        hid = macos._hid_idle_seconds()
        self.assertIsNotNone(hid)
        self.assertGreaterEqual(hid, 0.0)


@unittest.skipUnless(platform.system() == "Darwin", "macOS only")
class MacOSSessionTests(unittest.TestCase):
    def session(self, d):
        return patch.object(macos, "CGSessionCopyCurrentDictionary", return_value=d)

    def test_screen_locked(self):
        with self.session({"CGSSessionScreenIsLocked": True}):
            self.assertTrue(macos.is_screen_locked())
        with self.session({"kCGSSessionOnConsoleKey": True}):
            self.assertFalse(macos.is_screen_locked())

    def test_off_console_session_is_not_treated_as_locked(self):
        with self.session({"kCGSSessionOnConsoleKey": False}):
            self.assertFalse(macos.is_screen_locked())
            self.assertFalse(macos._on_console())

    def test_on_console(self):
        with self.session({"kCGSSessionOnConsoleKey": True}):
            self.assertTrue(macos._on_console())

    def test_missing_key_or_session_counts_as_on_console(self):
        with self.session({"kCGSessionLoginDoneKey": True}):
            self.assertTrue(macos._on_console())
        with self.session(None):
            self.assertTrue(macos._on_console())
            self.assertFalse(macos.is_screen_locked())


if __name__ == "__main__":
    unittest.main()
