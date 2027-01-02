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
        p301=(100, "runningboardd"),
        p302=(100, "WindowServer"),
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

    def test_iokit_level_on_is_enabled(self):
        # kIOPMAssertionLevelOn == 255 in the real IOPMCopyAssertionsByProcess
        on = dict(ASSERT_ON, AssertLevel=255)
        self.assertTrue(self.holds({100: [on]}))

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
        # All three are direct children of the foreground app, so only their
        # names keep them out.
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
        self.assertIsNone(media.seconds_since_seen(30.0))
        self.assertEqual(self.calls, 0)

    def test_probe_is_cached(self):
        media = self.make([True, False])
        self.assertEqual(media.seconds_since_seen(90.0), 0.0)
        self.clock += 10
        # Cached positive reports when the probe actually saw media.
        self.assertEqual(media.seconds_since_seen(95.0), 10.0)
        self.assertEqual(self.calls, 1)
        self.clock += 6
        self.assertIsNone(media.seconds_since_seen(101.0))
        self.assertEqual(self.calls, 2)

    def test_reset_drops_cache(self):
        media = self.make([True, False])
        self.assertEqual(media.seconds_since_seen(90.0), 0.0)
        media.reset()
        self.assertIsNone(media.seconds_since_seen(90.0))
        self.assertEqual(self.calls, 2)

    def test_probe_failure_means_no_media(self):
        media = self.make([OSError("boom")])
        with self.assertLogs("aw_watcher_afk.media", level="ERROR"):
            self.assertIsNone(media.seconds_since_seen(90.0))

    def test_repeated_probe_failures_log_one_traceback_until_recovery(self):
        media = self.make([OSError("boom"), OSError("boom"), False, OSError("again")])
        with self.assertLogs("aw_watcher_afk.media", level="DEBUG") as logs:
            self.assertIsNone(media.seconds_since_seen(90.0))
            self.clock += 15
            media.reset()  # Locking must not restart a persistent error's log flood.
            self.assertIsNone(media.seconds_since_seen(105.0))
            self.clock += 15
            self.assertIsNone(media.seconds_since_seen(120.0))
            self.clock += 15
            self.assertIsNone(media.seconds_since_seen(135.0))
        self.assertEqual([r.levelname for r in logs.records], ["ERROR", "DEBUG", "ERROR"])
        self.assertEqual(sum(r.exc_info is not None for r in logs.records), 2)

    def test_cache_age_stays_below_a_short_timeout(self):
        media = self.make([True, True], timeout=10)
        self.assertEqual(media.seconds_since_seen(10.0), 0.0)
        self.clock += 5
        # The 15 s cache would report a 10 s old sighting, i.e. a full timeout.
        self.assertEqual(media.seconds_since_seen(15.0), 0.0)
        self.assertEqual(self.calls, 2)

    def test_short_timeout_probes_before_going_afk(self):
        media = self.make([True], timeout=20)
        # With a 20s timeout a blind 60s interval would never probe.
        self.assertEqual(media.seconds_since_seen(10.0), 0.0)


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

    def seconds_since_seen(self, idle_seconds):
        answer = self.answers.pop(0)
        if answer is True:
            return 0.0
        return None if answer is False else answer

    def reset(self):
        self.resets += 1


class MediaLoopTests(unittest.TestCase):
    def run_loop(
        self,
        samples,
        datetime_class=SteppingDatetime,
        media=None,
        slept=lambda: 0,
        timeout=TIMEOUT,
        during_lock_check=lambda: None,
    ):
        """samples: (seconds_since_input, locked, media_active) per poll."""
        SteppingDatetime.calls = 0
        watcher = object.__new__(AFKWatcher)
        watcher.settings = SimpleNamespace(timeout=timeout, poll_time=POLL_TIME)
        watcher._initial_ppid = os.getppid()
        watcher.media = (
            ScriptedMedia(s[2] for s in samples if not s[1]) if media is None else media
        )
        idle = [s[0] for s in samples] + [KeyboardInterrupt()]
        locked = iter([s[1] for s in samples])

        def is_screen_locked():
            during_lock_check()
            return next(locked)

        with ExitStack() as stack:
            stack.enter_context(patch("aw_watcher_afk.afk.datetime", datetime_class))
            stack.enter_context(
                patch(
                    "aw_watcher_afk.afk.monotonic",
                    create=True,
                    side_effect=lambda: POLL_TIME * (SteppingDatetime.calls - 1)
                    + slept(),
                )
            )
            stack.enter_context(
                patch("aw_watcher_afk.afk.seconds_since_last_input", side_effect=idle)
            )
            stack.enter_context(
                patch("aw_watcher_afk.afk.is_screen_locked", is_screen_locked)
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

    def test_lock_after_media_beyond_timeout_starts_afk_at_lock(self):
        # Media kept the user active for ten minutes without input; locking must
        # not backdate AFK over that watched time.
        samples = [(300.0 + POLL_TIME * i, False, True) for i in range(120)] + [
            (900.0, True, False)
        ]
        calls = self.run_loop(samples)

        afk_pings = [c for c in calls if c.args[0]]
        self.assertEqual(afk_pings[0].kwargs["timestamp"], self.at(120) + MS)

    def test_stale_cached_media_does_not_extend_presence(self):
        # The probe saw media only at poll 0; later polls reuse the cache, which
        # reports how old that observation is. After it stops, AFK starts there.
        seen = [(300.0, False, True)]
        cached = [
            (300.0 + POLL_TIME * i, False, float(POLL_TIME * i)) for i in range(1, 3)
        ]
        silent = [(300.0 + POLL_TIME * i, False, False) for i in range(3, 60)]
        calls = self.run_loop(seen + cached + silent)

        afk_pings = [c for c in calls if c.args[0]]
        self.assertEqual(afk_pings[0].kwargs["timestamp"], self.at(0) + MS)

    def test_clock_rollback_does_not_extend_media_presence(self):
        class RolledBackDatetime(SteppingDatetime):
            @classmethod
            def now(cls, tz=None):
                now = SteppingDatetime.now(tz)
                if SteppingDatetime.calls > 1:
                    now -= timedelta(hours=1)
                return now

        samples = [(300.0, False, True)] + [
            (300.0 + POLL_TIME * i, False, False) for i in range(1, 50)
        ]
        calls = self.run_loop(samples, datetime_class=RolledBackDatetime)
        self.assertTrue(any(c.args[0] for c in calls))
        self.assertTrue(calls[-1].args[0])

    def test_sleep_invalidates_positive_cache_and_ages_last_observation(self):
        class WakeDatetime(SteppingDatetime):
            @classmethod
            def now(cls, tz=None):
                now = SteppingDatetime.now(tz)
                if SteppingDatetime.calls > 1:
                    now += timedelta(hours=8)
                return now

        results = iter([True, False])
        probes = []

        def probe():
            probes.append(SteppingDatetime.calls)
            return next(results)

        # Like macOS mach_absolute_time, this clock does not advance in sleep.
        media = MediaPresence(
            probe, TIMEOUT, clock=lambda: POLL_TIME * (SteppingDatetime.calls - 1)
        )
        calls = self.run_loop(
            [(300.0, False, True), (29105.0, False, False)],
            datetime_class=WakeDatetime,
            media=media,
        )
        self.assertEqual(probes, [1])
        self.assertTrue(calls[-1].args[0])
        # Do not backdate AFK across the preceding watched interval.
        self.assertEqual(calls[-1].kwargs["timestamp"], NOW + MS)
        self.assertEqual(calls[-1].kwargs["duration"], 28805.0)

    def test_sleep_is_afk_where_the_clock_runs_on(self):
        # Windows: monotonic time includes sleep, and the display request of a
        # video that was open before is still there after waking up.
        def slept():
            return 8 * 3600 if SteppingDatetime.calls > 2 else 0

        class WakeDatetime(SteppingDatetime):
            @classmethod
            def now(cls, tz=None):
                now = SteppingDatetime.now(tz)
                return now + timedelta(seconds=slept())

        calls = self.run_loop(
            [(300.0 + POLL_TIME * i, False, True) for i in range(2)]
            + [(29110.0, False, True)],
            datetime_class=WakeDatetime,
            slept=slept,
        )
        self.assertTrue(calls[-1].args[0])
        self.assertEqual(calls[-1].kwargs["timestamp"], self.at(1) + MS)
        self.assertEqual(calls[-1].kwargs["duration"], 8 * 3600 + POLL_TIME)

    def test_a_slow_lock_check_is_not_taken_for_sleep(self):
        # logind or the session bus can take seconds to answer.
        spent = []

        class SlowDatetime(SteppingDatetime):
            @classmethod
            def now(cls, tz=None):
                return SteppingDatetime.now(tz) + timedelta(seconds=sum(spent))

        media = ScriptedMedia([True] * 3)
        self.run_loop(
            [(100.0 + POLL_TIME * i, False, True) for i in range(3)],
            datetime_class=SlowDatetime,
            media=media,
            slept=lambda: sum(spent),
            during_lock_check=lambda: spent.append(0 if spent else 2 * POLL_TIME),
        )
        self.assertEqual(media.resets, 0)

    def test_a_timeout_as_short_as_the_poll_is_not_taken_for_sleep(self):
        # Polls are always a little further apart than poll_time.
        def late():
            return 0.01 * SteppingDatetime.calls

        class LateDatetime(SteppingDatetime):
            @classmethod
            def now(cls, tz=None):
                now = SteppingDatetime.now(tz)
                return now + timedelta(seconds=late())

        calls = self.run_loop(
            [(100.0 + POLL_TIME * i, False, True) for i in range(4)],
            datetime_class=LateDatetime,
            slept=late,
            timeout=POLL_TIME,
        )
        self.assertTrue(all(not c.args[0] for c in calls))

    def test_playback_after_wake_does_not_erase_sleep(self):
        class WakeDatetime(SteppingDatetime):
            @classmethod
            def now(cls, tz=None):
                now = SteppingDatetime.now(tz)
                if SteppingDatetime.calls > 1:
                    now += timedelta(hours=8)
                return now

        probes = []

        def probe():
            probes.append(SteppingDatetime.calls)
            return True

        media = MediaPresence(
            probe, TIMEOUT, clock=lambda: POLL_TIME * (SteppingDatetime.calls - 1)
        )
        calls = self.run_loop(
            [(300.0, False, True), (29105.0, False, True), (29110.0, False, True)],
            datetime_class=WakeDatetime,
            media=media,
        )
        afk_calls = [c for c in calls if c.args[0]]
        self.assertTrue(afk_calls)
        self.assertEqual(afk_calls[0].kwargs["timestamp"], NOW + MS)
        self.assertEqual(afk_calls[0].kwargs["duration"], 28805.0)
        self.assertFalse(calls[-1].args[0])
        self.assertEqual(
            calls[-1].kwargs["timestamp"], NOW + timedelta(seconds=28810) + MS
        )
        self.assertEqual(probes, [1, 3])

    def test_media_seen_before_lock_is_forgotten(self):
        samples = [(100.0, False, True), (110.0, True, True), (115.0, False, False)]
        calls = self.run_loop(samples)

        self.assertEqual(
            [c.args[0] for c in calls], [False, False, True, True, False]
        )


if __name__ == "__main__":
    unittest.main()
