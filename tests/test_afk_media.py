import os
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from aw_watcher_afk.afk import AFKWatcher
from aw_watcher_afk.media import (
    MediaPresence,
    ProcessInfo,
    foreground_holds_display_assertion,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
POLL_TIME = 5
TIMEOUT = 180
MS = timedelta(milliseconds=1)

ASSERT_ON = {"AssertType": "PreventUserIdleDisplaySleep", "AssertLevel": 1}
FRONT = 100


def procs(**by_pid):
    return {int(k[1:]): ProcessInfo(*v) for k, v in by_pid.items()}


class HolderTests(unittest.TestCase):
    table = procs(
        p100=(1, "firefox"),
        p101=(100, "plugin-container"),
        p102=(101, "grandchild"),
        p200=(1, "Music"),
        p300=(100, "caffeinate"),
        p301=(1, "runningboardd"),
        p302=(1, "WindowServer"),
    )

    def holds(self, assertions):
        return foreground_holds_display_assertion(assertions, FRONT, self.table)

    def test_foreground_holder(self):
        self.assertTrue(self.holds({100: [ASSERT_ON]}))

    def test_legacy_assertion_type(self):
        legacy = {"AssertType": "NoDisplaySleepAssertion", "AssertLevel": 1}
        self.assertTrue(self.holds({100: [legacy]}))

    def test_direct_child_of_foreground(self):
        self.assertTrue(self.holds({101: [ASSERT_ON]}))

    def test_grandchild_is_not_followed(self):
        self.assertFalse(self.holds({102: [ASSERT_ON]}))

    def test_unrelated_background_process(self):
        self.assertFalse(self.holds({200: [ASSERT_ON]}))

    def test_disabled_assertion(self):
        off = dict(ASSERT_ON, AssertLevel=0)
        self.assertFalse(self.holds({100: [off]}))

    def test_user_is_active_is_not_media(self):
        active = {"AssertType": "UserIsActive", "AssertLevel": 1}
        self.assertFalse(self.holds({100: [active]}))

    def test_on_behalf_of_foreground_does_not_count(self):
        proxied = dict(ASSERT_ON, AssertionOnBehalfOfPID=FRONT)
        self.assertFalse(self.holds({200: [proxied]}))

    def test_excluded_holders_never_count(self):
        # caffeinate is a direct child of the foreground app; the others could
        # be matched only by name.
        for pid in (300, 301, 302):
            self.assertFalse(self.holds({pid: [ASSERT_ON]}), pid)


class MediaPresenceTests(unittest.TestCase):
    def make(self, results, timeout=TIMEOUT):
        self.clock = 0.0
        self.calls = 0
        results = list(results)

        def probe():
            self.calls += 1
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        return MediaPresence(probe, timeout, clock=lambda: self.clock)

    def test_no_probe_while_input_is_recent(self):
        media = self.make([True])
        self.assertFalse(media.active(30.0))
        self.assertEqual(self.calls, 0)

    def test_probe_is_cached(self):
        media = self.make([True, False])
        self.assertTrue(media.active(90.0))
        self.clock += 10
        self.assertTrue(media.active(95.0))
        self.assertEqual(self.calls, 1)
        self.clock += 6
        self.assertFalse(media.active(101.0))
        self.assertEqual(self.calls, 2)

    def test_reset_drops_cache(self):
        media = self.make([True, False])
        self.assertTrue(media.active(90.0))
        media.reset()
        self.assertFalse(media.active(90.0))
        self.assertEqual(self.calls, 2)

    def test_probe_failure_means_no_media(self):
        media = self.make([OSError("boom")])
        with self.assertLogs("aw_watcher_afk.media", level="ERROR"):
            self.assertFalse(media.active(90.0))

    def test_short_timeout_probes_before_going_afk(self):
        media = self.make([True], timeout=20)
        # With a 20s timeout a blind 60s interval would never probe.
        self.assertTrue(media.active(10.0))


class SteppingDatetime(datetime):
    calls = 0

    @classmethod
    def now(cls, tz=None):
        cls.calls += 1
        return NOW + timedelta(seconds=POLL_TIME * (cls.calls - 1))


class ScriptedMedia:
    """Stands in for MediaPresence: one scripted answer per poll."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.resets = 0

    def active(self, idle_seconds):
        return self.answers.pop(0)

    def reset(self):
        self.resets += 1


class MediaLoopTests(unittest.TestCase):
    def run_loop(self, samples):
        """samples: (seconds_since_input, locked, media_active) per poll."""
        SteppingDatetime.calls = 0
        watcher = object.__new__(AFKWatcher)
        watcher.settings = SimpleNamespace(timeout=TIMEOUT, poll_time=POLL_TIME)
        watcher._initial_ppid = os.getppid()
        watcher.media = ScriptedMedia(s[2] for s in samples if not s[1])
        idle = [s[0] for s in samples] + [KeyboardInterrupt()]
        locked = [s[1] for s in samples]
        with ExitStack() as stack:
            stack.enter_context(patch("aw_watcher_afk.afk.datetime", SteppingDatetime))
            stack.enter_context(
                patch("aw_watcher_afk.afk.seconds_since_last_input", side_effect=idle)
            )
            stack.enter_context(
                patch("aw_watcher_afk.afk.is_screen_locked", side_effect=locked)
            )
            stack.enter_context(patch("aw_watcher_afk.afk.sleep"))
            ping = stack.enter_context(patch.object(watcher, "ping"))
            watcher.heartbeat_loop()
        return ping.call_args_list

    @staticmethod
    def at(poll):
        return NOW + timedelta(seconds=POLL_TIME * poll)

    def test_media_keeps_not_afk_past_the_timeout(self):
        # Idle for 10 minutes with media playing throughout.
        samples = [(100.0 + POLL_TIME * i, False, True) for i in range(120)]
        calls = self.run_loop(samples)

        self.assertTrue(all(not c.args[0] for c in calls))
        # Presence is anchored at each observation, not at the last real input.
        self.assertEqual(calls[-1].kwargs["timestamp"], self.at(119))

    def test_media_starting_while_afk_resumes_at_observation(self):
        samples = [(200.0, False, False)] + [
            (205.0 + POLL_TIME * i, False, True) for i in range(3)
        ]
        calls = self.run_loop(samples)

        self.assertEqual([c.args[0] for c in calls][:3], [False, True, True])
        resume = [c for c in calls if not c.args[0]][-3]
        self.assertEqual(resume.kwargs["timestamp"], self.at(1) + MS)

    def test_media_stopping_does_not_backdate_afk(self):
        # Media for 20 polls (until t=95s), then nothing for longer than the
        # timeout. Real input stopped long before the media started.
        playing = [(300.0 + POLL_TIME * i, False, True) for i in range(20)]
        silent = [(300.0 + POLL_TIME * i, False, False) for i in range(20, 70)]
        calls = self.run_loop(playing + silent)

        afk_pings = [c for c in calls if c.args[0]]
        self.assertTrue(afk_pings)
        # AFK starts when the media was last seen, not at the last input.
        self.assertEqual(afk_pings[0].kwargs["timestamp"], self.at(19) + MS)
        became_afk = [i for i, c in enumerate(calls) if c.args[0]][0]
        self.assertTrue(all(not c.args[0] for c in calls[:became_afk]))

    def test_lock_beats_media_and_is_not_backdated_on_unlock(self):
        samples = (
            [(100.0 + POLL_TIME * i, False, True) for i in range(4)]
            + [(120.0 + POLL_TIME * i, True, True) for i in range(3)]
            + [(135.0, False, False)]
        )
        calls = self.run_loop(samples)

        lock_at = self.at(4)
        afk_pings = [c for c in calls if c.args[0]]
        self.assertEqual(afk_pings[0].kwargs["timestamp"], lock_at + MS)
        # Unlocked without input or media: presence resumes at unlock detection,
        # never inside the locked interval.
        self.assertEqual([c.args[0] for c in calls[-2:]], [True, False])
        self.assertEqual(calls[-1].kwargs["timestamp"], self.at(7) + MS)

    def test_media_seen_before_lock_is_forgotten(self):
        samples = [(100.0, False, True), (110.0, True, True), (115.0, False, False)]
        calls = self.run_loop(samples)

        self.assertEqual(
            [c.args[0] for c in calls], [False, False, True, True, False]
        )


if __name__ == "__main__":
    unittest.main()
