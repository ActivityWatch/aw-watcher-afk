"""--detect-media: the switch, and each platform's sources of evidence."""

import json
import platform
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from aw_watcher_afk import afk, inhibitors
from aw_watcher_afk.media import MediaPresence, any_probe


def failing():
    raise OSError("cannot tell")


class AnyProbeTests(unittest.TestCase):
    def test_one_source_is_enough(self):
        self.assertTrue(any_probe([lambda: False, lambda: True])())
        self.assertFalse(any_probe([lambda: False, lambda: None])())

    def test_a_failing_source_does_not_hide_another(self):
        self.assertTrue(any_probe([failing, lambda: True])())

    def test_a_failure_is_reported_if_nothing_was_seen(self):
        with self.assertRaises(OSError):
            any_probe([failing, lambda: False])()


class SwitchTests(unittest.TestCase):
    def _watcher(self, **args):
        args = SimpleNamespace(
            **{"host": None, "port": None, "timeout": None, "poll_time": None, **args}
        )
        config = {"timeout": 180, "poll_time": 5}
        with patch.object(afk, "ActivityWatchClient"), patch.object(
            afk, "load_config", return_value=config
        ):
            return afk.AFKWatcher(args, testing=True)

    def test_off_by_default(self):
        self.assertIsNone(self._watcher(detect_media=False).media)

    def test_one_switch_asks_every_source_of_this_platform(self):
        probes = [MagicMock(return_value=False), MagicMock(return_value=True)]
        with patch.object(afk, "MEDIA_PROBES", probes):
            media = self._watcher(detect_media=True).media
        self.assertIsInstance(media, MediaPresence)
        self.assertIsNotNone(media.seconds_since_seen(100))
        for probe in probes:
            probe.assert_called_once_with()

    def test_every_platform_has_a_video_and_a_microphone_source(self):
        self.assertEqual(len(afk.MEDIA_PROBES), 2)
        self.assertIn(
            afk.MEDIA_PROBES[1].__name__, ("is_microphone_in_use", "is_call_on")
        )


class InhibitorTests(unittest.TestCase):
    """Answers as `busctl --json=short` prints them."""

    def _ask(self, answers):
        def run(command, **_kwargs):
            method = command[command.index("call") + 4]
            path = command[command.index("call") + 2]
            for key in ((path, method), method):
                if key in answers:
                    answer = answers[key]
                    if callable(answer):
                        answer = answer(int(command[-1]))
                    out = json.dumps({"type": "?", "data": [answer]})
                    return SimpleNamespace(returncode=0, stdout=out)
            return SimpleNamespace(returncode=1, stdout="")

        with patch.object(inhibitors.shutil, "which", return_value="busctl"), patch(
            "aw_watcher_afk.inhibitors.subprocess.run", run
        ):
            return inhibitors.app_keeps_screen_on()

    def _gnome(self, *flags):
        answers = {"GetInhibitors": [f"/i{n}" for n in range(len(flags))]}
        answers.update({(f"/i{n}", "GetFlags"): flag for n, flag in enumerate(flags)})
        return self._ask(answers)

    def test_gnome(self):
        self.assertIs(self._gnome(), False)
        self.assertIs(self._gnome(8), True)
        self.assertIs(self._gnome(4 | 8), True)
        # Playing sound: keeps the computer awake, but not the screen.
        self.assertIs(self._gnome(4), False)
        self.assertIs(self._gnome(4, 8), True)

    def test_gnome_request_released_while_asking(self):
        self.assertIs(self._ask({"GetInhibitors": ["/gone"]}), False)

    def test_kde(self):
        logout, screen = 1, 4

        def kde(*held):
            return self._ask({"HasInhibition": lambda asked: bool(asked & sum(held))})

        self.assertIs(kde(), False)
        self.assertIs(kde(screen), True)
        self.assertIs(kde(logout), False)
        self.assertIs(kde(logout, screen), True)

    def test_unknown_without_a_known_desktop(self):
        self.assertIsNone(self._ask({}))
        with patch.object(inhibitors.shutil, "which", return_value=None):
            self.assertIsNone(inhibitors.app_keeps_screen_on())


@unittest.skipUnless(platform.system() == "Windows", "real Windows calls")
class WindowsTests(unittest.TestCase):
    def test_display_request_is_seen_and_ends(self):
        import ctypes

        from aw_watcher_afk.windows import app_keeps_display_on

        continuous, display = 0x80000000, 0x2
        before = app_keeps_display_on()
        ctypes.windll.kernel32.SetThreadExecutionState(continuous | display)
        try:
            self.assertIs(app_keeps_display_on(), True)
        finally:
            ctypes.windll.kernel32.SetThreadExecutionState(continuous)
        self.assertIs(app_keeps_display_on(), before)

    def test_microphone_records_in_the_registry(self):
        import time
        import winreg

        from aw_watcher_afk import windows

        root = r"Software\aw-watcher-afk-test"
        app = root + r"\NonPackaged\C:#call.exe"
        now = int((time.time() + 11_644_473_600) * 10_000_000)

        def used(start, stop):
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, app) as key:
                for name, value in (("Start", start), ("Stop", stop)):
                    winreg.SetValueEx(
                        key, "LastUsedTime" + name, 0, winreg.REG_QWORD, value
                    )
            uses = list(windows._microphone_uses(root))
            with patch.object(windows, "_microphone_uses", return_value=uses):
                return windows.is_microphone_in_use()

        try:
            self.assertIs(used(now, 0), True)
            self.assertIs(used(now - 10, now), False)
            # Cut off by a power loss, a year ago.
            self.assertIs(used(now - 365 * 86400 * 10_000_000, 0), False)
        finally:
            for key in (app, root + r"\NonPackaged", root):
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
        self.assertEqual(list(windows._microphone_uses(root)), [])
        self.assertIsInstance(windows.is_microphone_in_use(), bool)


@unittest.skipUnless(platform.system() == "Darwin", "real CoreAudio calls")
class MacOSMicrophoneTests(unittest.TestCase):
    def test_coreaudio_answers(self):
        from aw_watcher_afk import macos

        pids = macos._recording_pids()
        print("recording pids:", pids, platform.mac_ver()[0], file=sys.stderr)
        if tuple(map(int, platform.mac_ver()[0].split(".")[:2])) >= (14, 2):
            self.assertIsInstance(pids, list)
            # The two properties the answer is made of can really be read.
            processes = macos._audio_uint32s(1, b"prs#")
            read = []
            for process in processes:
                try:
                    (running,) = macos._audio_uint32s(process, b"piri")
                    (pid,) = macos._audio_uint32s(process, b"ppid")
                    read.append((running, pid))
                except OSError:
                    pass  # ended since it was listed
            if not read:
                self.skipTest("no program uses audio on this machine")
            self.assertTrue(all(r in (0, 1) and pid > 0 for r, pid in read))
        self.assertIn(macos.is_microphone_in_use(), (True, False, None))

    def test_only_this_users_programs_other_than_siri_count(self):
        import os

        from aw_watcher_afk import macos

        table = {
            5: macos.ProcessInfo(1, "corespeechd", os.getuid()),
            6: macos.ProcessInfo(1, "zoom", os.getuid()),
            7: macos.ProcessInfo(1, "zoom", os.getuid() + 1),
        }
        with patch.object(macos, "_process_table", return_value=table), patch.object(
            macos, "_on_console", return_value=True
        ):
            for pids, expected in (
                ([], False),
                ([5], False),
                ([5, 6], True),
                ([5, 7], False),
            ):
                with patch.object(macos, "_recording_pids", return_value=pids):
                    self.assertIs(macos.is_microphone_in_use(), expected)
            with patch.object(macos, "_recording_pids", return_value=None):
                self.assertIsNone(macos.is_microphone_in_use())
        with patch.object(macos, "_recording_pids", return_value=[6]), patch.object(
            macos, "_process_table", return_value=table
        ), patch.object(macos, "_on_console", return_value=False):
            self.assertIs(macos.is_microphone_in_use(), False)

    def test_video_in_a_session_behind_another_user_does_not_count(self):
        from aw_watcher_afk import macos

        video = {5: [{"AssertType": "PreventUserIdleDisplaySleep", "AssertLevel": 255}]}
        table = {5: macos.ProcessInfo(1, "firefox", 501)}
        with patch.object(
            macos, "_assertions_by_pid", return_value=video
        ), patch.object(macos, "_foreground_pid", return_value=5), patch.object(
            macos, "_process_table", return_value=table
        ):
            for on_console in (True, False):
                with patch.object(macos, "_on_console", return_value=on_console):
                    self.assertIs(macos.frontmost_app_keeps_display_awake(), on_console)


if __name__ == "__main__":
    unittest.main()
