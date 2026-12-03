import platform
import unittest
from unittest.mock import patch

if platform.system() == "Darwin":
    from aw_watcher_afk import macos


@unittest.skipUnless(platform.system() == "Darwin", "macOS only")
class MacOSIdleTests(unittest.TestCase):
    def setUp(self):
        macos._warned_stale = False

    def idle(self, cg, hid):
        with patch.object(
            macos, "CGEventSourceSecondsSinceLastEventType", return_value=cg
        ), patch.object(macos, "_hid_idle_seconds", return_value=hid):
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

    def test_real_hid_idle_time_is_readable(self):
        hid = macos._hid_idle_seconds()
        self.assertIsNotNone(hid)
        self.assertGreaterEqual(hid, 0.0)


@unittest.skipUnless(platform.system() == "Darwin", "macOS only")
class MacOSSessionTests(unittest.TestCase):
    def locked(self, session):
        with patch.object(
            macos, "CGSessionCopyCurrentDictionary", return_value=session
        ):
            return macos.is_screen_locked()

    def test_session_on_console_and_unlocked(self):
        self.assertFalse(self.locked({"kCGSSessionOnConsoleKey": True}))

    def test_screen_locked(self):
        self.assertTrue(
            self.locked(
                {"kCGSSessionOnConsoleKey": True, "CGSSessionScreenIsLocked": True}
            )
        )

    def test_session_switched_away_counts_as_locked(self):
        # Fast user switching: another user is in front of this session.
        self.assertTrue(self.locked({"kCGSSessionOnConsoleKey": False}))

    def test_missing_console_key_is_not_locked(self):
        self.assertFalse(self.locked({"kCGSessionLoginDoneKey": True}))

    def test_no_session(self):
        self.assertFalse(self.locked(None))


if __name__ == "__main__":
    unittest.main()
