"""Win32 desktop API doubles; runnable without Windows or a display."""

import ctypes
import importlib.util
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_afk_media

spec = importlib.util.spec_from_file_location(
    "windows_backend", Path(__file__).parents[1] / "aw_watcher_afk" / "windows.py"
)
windows = importlib.util.module_from_spec(spec)
spec.loader.exec_module(windows)


class WindowsScreenLockTests(unittest.TestCase):
    def setUp(self):
        # A handle above 32 bits also guards against accidental integer narrowing
        # in the Python control flow; real ABI validation still needs Windows.
        self.desktop = 0x123456789
        self.error = 122  # ERROR_INSUFFICIENT_BUFFER on the sizing query
        self.name = "Default"
        self.api = SimpleNamespace(
            OpenInputDesktop=Mock(return_value=self.desktop),
            GetUserObjectInformationW=Mock(side_effect=self.query_name),
            CloseDesktop=Mock(return_value=1),
        )
        # What WTSQuerySessionInformationW answers: WTSINFOEXW up to SessionFlags,
        # which is 0 when locked, 1 when unlocked and -1 when Windows can't tell.
        self.session = [1, 0, 2, 0, 1]
        self.wts = SimpleNamespace(
            WTSQuerySessionInformationW=Mock(side_effect=self.query_session),
            WTSFreeMemory=Mock(),
        )
        libraries = {"user32": self.api, "wtsapi32": self.wts}
        self.loader = self.start_patch(
            patch.object(
                ctypes,
                "WinDLL",
                side_effect=lambda name, **kwargs: libraries[name],
                create=True,
            )
        )
        self.version = (10, 0, 22631)
        self.start_patch(
            patch.object(
                sys, "getwindowsversion", side_effect=lambda: self.version, create=True
            )
        )
        self.start_patch(patch.object(windows, "_failed_lock_checks", set()))
        self.start_patch(
            patch.object(
                ctypes, "get_last_error", side_effect=lambda: self.error, create=True
            )
        )

    def start_patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def query_session(self, server, session, info_class, buffer, size):
        self.assertEqual((server, session, info_class), (None, 0xFFFFFFFF, 25))
        if self.session is None:
            return 0
        self.memory = (ctypes.c_int32 * len(self.session))(*self.session)
        buffer._obj.value = ctypes.addressof(self.memory)
        size._obj.value = ctypes.sizeof(self.memory)
        return 1

    def test_lock_screen_on_the_default_desktop_is_locked(self):
        # Windows 10 and 11 show clock and picture (LockApp.exe) on Default.
        self.session[4] = 0
        self.assertEqual(self.name, "Default")
        self.assertTrue(windows.is_screen_locked())
        self.wts.WTSFreeMemory.assert_called_once()

    def test_session_that_is_not_known_to_be_locked(self):
        for session in ([1, 0, 2, 0, 1], [1, 0, 2, 0, -1], [0, 0, 2, 0, 0], [1], None):
            with self.subTest(session=session):
                self.session = session
                self.wts.WTSFreeMemory.reset_mock()
                self.assertFalse(windows.is_screen_locked())
                self.assertEqual(
                    self.wts.WTSFreeMemory.call_count, 0 if session is None else 1
                )

    def test_desktop_is_still_asked_when_the_session_check_fails(self):
        self.wts.WTSQuerySessionInformationW.side_effect = AttributeError("no API")
        self.name = "Winlogon"
        with self.assertLogs(windows.logger, "ERROR"):
            self.assertTrue(windows.is_screen_locked())

    def test_windows_7_reports_the_lock_flag_the_wrong_way_round(self):
        self.version = (6, 1, 7601)
        self.session[4] = 0  # unlocked, on Windows 7
        self.assertFalse(windows.is_screen_locked())
        self.session[4] = 1
        self.name = "Winlogon"
        self.assertTrue(windows.is_screen_locked())

    def test_one_failing_check_does_not_hide_the_other(self):
        self.wts.WTSQuerySessionInformationW.side_effect = AttributeError("no API")
        with self.assertLogs(windows.logger, "ERROR") as logs:
            self.assertFalse(windows.is_screen_locked())
            self.api.OpenInputDesktop.side_effect = AttributeError("no such API")
            self.assertFalse(windows.is_screen_locked())
            self.assertFalse(windows.is_screen_locked())
        self.assertEqual(
            [record.getMessage().split(": ")[1] for record in logs.records],
            ["_session_is_locked", "_input_desktop_is_locked"],
        )

    def query_name(self, desktop, index, buffer, size, needed):
        self.assertEqual(desktop, self.desktop)
        self.assertEqual(index, 2)  # UOI_NAME
        needed._obj.value = (len(self.name) + 1) * ctypes.sizeof(ctypes.c_wchar)
        if buffer is None:
            self.assertEqual(size, 0)
            return 0
        self.assertGreaterEqual(size, needed._obj.value)
        buffer.value = self.name
        return 1

    def test_locking_ends_presence_although_a_video_plays_on(self):
        # The lock screen with clock and picture (session flag 0 on Default), and
        # the sign-in prompt (Winlogon).
        for flag, desktop in [(0, "Default"), (1, "Winlogon")]:
            with self.subTest(desktop=desktop):
                samples = []
                for poll in range(120):
                    locked = poll >= 60
                    self.session[4] = flag if locked else 1
                    self.name = desktop if locked else "Default"
                    idle = 100.0 + test_afk_media.POLL_TIME * poll
                    samples.append((idle, windows.is_screen_locked(), True))
                loop = test_afk_media.MediaLoopTests()
                pings = loop.run_loop(samples)
                afk = [call for call in pings if call.args[0]]
                self.assertFalse(any(call.args[0] for call in pings[:60]))
                self.assertEqual(
                    afk[0].kwargs["timestamp"], loop.at(60) + test_afk_media.MS
                )
                self.assertIs(pings[-1].args[0], True)

    def test_default_is_unlocked_and_other_desktops_are_locked(self):
        for name, locked in [
            ("Default", False),
            ("default", False),
            ("Winlogon", True),
            ("SecureDesktop", True),
            ("", False),
        ]:
            with self.subTest(name=name):
                self.name = name
                self.api.CloseDesktop.reset_mock()
                self.assertEqual(windows.is_screen_locked(), locked)
                self.api.OpenInputDesktop.assert_called_with(0, False, 1)
                self.api.CloseDesktop.assert_called_once_with(self.desktop)
        self.loader.assert_called_with("user32", use_last_error=True)
        self.assertIs(self.api.OpenInputDesktop.restype, ctypes.wintypes.HANDLE)
        self.assertIs(self.api.CloseDesktop.argtypes[0], ctypes.wintypes.HANDLE)
        self.assertIs(
            self.api.GetUserObjectInformationW.argtypes[0], ctypes.wintypes.HANDLE
        )

    def test_access_denied_opening_desktop_means_locked(self):
        self.api.OpenInputDesktop.return_value = None
        self.error = 5
        self.assertTrue(windows.is_screen_locked())
        self.api.GetUserObjectInformationW.assert_not_called()
        self.api.CloseDesktop.assert_not_called()

    def test_other_open_failure_falls_back_to_idle_detection(self):
        self.api.OpenInputDesktop.return_value = None
        self.error = 6
        self.assertFalse(windows.is_screen_locked())
        self.api.CloseDesktop.assert_not_called()

    def test_sizing_failure_closes_desktop(self):
        self.api.GetUserObjectInformationW.side_effect = None
        self.api.GetUserObjectInformationW.return_value = 0
        for error, locked in [(5, True), (6, False)]:
            with self.subTest(error=error):
                self.error = error
                self.api.CloseDesktop.reset_mock()
                self.assertEqual(windows.is_screen_locked(), locked)
                self.api.CloseDesktop.assert_called_once_with(self.desktop)

    def test_name_query_failure_closes_desktop(self):
        def fail_second_query(*args):
            if args[2] is None:
                self.error = 122
                return self.query_name(*args)
            self.error = query_error
            return 0

        self.api.GetUserObjectInformationW.side_effect = fail_second_query
        for query_error, locked in [(5, True), (6, False)]:
            with self.subTest(error=query_error):
                self.api.CloseDesktop.reset_mock()
                self.api.GetUserObjectInformationW.reset_mock()
                self.assertEqual(windows.is_screen_locked(), locked)
                self.assertEqual(self.api.GetUserObjectInformationW.call_count, 2)
                self.api.CloseDesktop.assert_called_once_with(self.desktop)

    def test_desktop_is_closed_even_if_python_query_raises(self):
        self.api.GetUserObjectInformationW.side_effect = RuntimeError("query failed")
        with self.assertRaises(RuntimeError):
            windows._input_desktop_is_locked()
        self.api.CloseDesktop.assert_called_once_with(self.desktop)

    def test_any_error_means_unlocked_and_is_logged_once(self):
        self.api.OpenInputDesktop.side_effect = AttributeError("no such API")
        with self.assertLogs(windows.logger, "ERROR") as logs:
            self.assertFalse(windows.is_screen_locked())
            self.assertFalse(windows.is_screen_locked())
        self.assertEqual(len(logs.records), 1)
        self.assertIn("lock check failed", logs.records[0].getMessage())

    def test_loading_user32_failing_means_unlocked(self):
        self.loader.side_effect = OSError("no user32")
        self.assertFalse(windows.is_screen_locked())


if __name__ == "__main__":
    unittest.main()
