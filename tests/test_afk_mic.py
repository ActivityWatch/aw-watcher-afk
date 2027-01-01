import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aw_watcher_afk.afk import AFKWatcher
from aw_watcher_afk.audio import (
    AudioActivityDetector,
    _has_non_monitor_stream,
    _parse_stream_targets,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
POLL_TIME = 5

# Short stream rows contain numeric device indices, not device names.
MIC_STREAM = "5\t4\t22\tprotocol-native.c\ts16le 2ch 44100Hz\n"
PLAYBACK_STREAM = "9\t4\t33\tprotocol-native.c\ts16le 2ch 44100Hz\n"
MONITOR_STREAM = "3\t8\t22\tprotocol-native.c\ts16le 2ch 44100Hz\n"
DEVICES = (
    "4\talsa_input.pci-0000_00_1f.3.analog-stereo\tmodule-alsa-card.c\n"
    "8\talsa_output.pci-0000_00_1f.3.analog-stereo.monitor\tmodule-alsa-card.c\n"
)


class ParserTests(unittest.TestCase):
    def test_resolve_numeric_stream_target(self):
        self.assertEqual(
            _parse_stream_targets(MIC_STREAM, DEVICES),
            ["alsa_input.pci-0000_00_1f.3.analog-stereo"],
        )

    def test_empty_output_has_no_streams(self):
        self.assertEqual(_parse_stream_targets(""), [])
        self.assertFalse(_has_non_monitor_stream(""))

    def test_non_monitor_stream_detected(self):
        self.assertTrue(_has_non_monitor_stream(MIC_STREAM, DEVICES))

    def test_monitor_stream_is_not_user_activity(self):
        self.assertFalse(_has_non_monitor_stream(MONITOR_STREAM, DEVICES))

    def test_mixed_streams_count_when_any_is_non_monitor(self):
        self.assertTrue(_has_non_monitor_stream(MONITOR_STREAM + MIC_STREAM, DEVICES))

    def test_short_malformed_line_is_unknown(self):
        self.assertIsNone(_has_non_monitor_stream("7\n", DEVICES))

    def test_missing_device_metadata_is_unknown(self):
        self.assertIsNone(_has_non_monitor_stream(MONITOR_STREAM, ""))


# Relevant fields from LC_ALL=C pactl list source-outputs / sink-inputs.
ACTIVE_MIC = "Source Output #5\n\tSource: 4\n\tCorked: no\n"
CORKED_MIC = "Source Output #5\n\tSource: 4\n\tCorked: yes\n"
ACTIVE_MONITOR = "Source Output #3\n\tSource: 8\n\tCorked: no\n"
ACTIVE_PLAYBACK = "Sink Input #9\n\tSink: 4\n\tCorked: no\n"


class DetectorTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "pactl executable fixture is Linux-only")
    def test_non_ascii_pactl_metadata_under_ascii_parent_locale(self):
        # Use real subprocess decoding, not a mocked subprocess.run result.
        with tempfile.TemporaryDirectory() as directory:
            pactl = Path(directory) / "pactl"
            pactl.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "kind = sys.argv[-1]\n"
                "if kind in ('sources', 'sinks'):\n"
                f"    output = {DEVICES.encode('utf-8')!r}\n"
                "else:\n"
                f"    output = ({ACTIVE_MIC.encode('utf-8')!r}\n"
                f"              if kind == 'source-outputs' else {ACTIVE_PLAYBACK.encode('utf-8')!r})\n"
                "    output += b'\\tProperties:\\n\\t\\tmedia.name = \\\"Caf\\xc3\\xa9\\xff\\\"\\n'\n"
                "sys.stdout.buffer.write(output)\n"
                "sys.stderr.buffer.write(b'diagnostic: \\xff\\n')\n"
            )
            pactl.chmod(0o700)
            # Disable Python's automatic UTF-8 mode and locale coercion in the
            # detector process itself, not just in the pactl child environment.
            result = subprocess.run(
                [
                    sys.executable, "-X", "utf8=0", "-c",
                    "import locale; "
                    "from aw_watcher_afk.audio import AudioActivityDetector; "
                    "assert locale.getpreferredencoding(False) in ('ANSI_X3.4-1968', 'US-ASCII', 'ascii'); "
                    f"detector = AudioActivityDetector(pactl={str(pactl)!r}); "
                    "assert detector.is_microphone_in_use() is True; "
                    "assert detector.is_audio_playing() is True",
                ],
                env={**os.environ, "LC_ALL": "C", "PYTHONCOERCECLOCALE": "0"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_corked_stream_is_not_microphone_activity(self):
        detector = AudioActivityDetector(pactl="/usr/bin/pactl")
        with patch(
            "aw_watcher_afk.audio.subprocess.run",
            side_effect=lambda argv, **kwargs: SimpleNamespace(
                returncode=0,
                stdout=(
                    DEVICES
                    if argv[-1] == "sources"
                    else MIC_STREAM
                    if "short" in argv
                    else CORKED_MIC
                ),
            ),
        ) as run:
            self.assertIs(detector.is_microphone_in_use(), False)
        self.assertEqual(
            run.call_args.args[0], ["/usr/bin/pactl", "list", "source-outputs"]
        )
        self.assertEqual(run.call_args.kwargs["env"]["LC_ALL"], "C")

    def test_corked_playback_is_not_playing(self):
        detector = AudioActivityDetector(pactl="/usr/bin/pactl")
        with patch(
            "aw_watcher_afk.audio._run_pactl",
            return_value=ACTIVE_PLAYBACK.replace("Corked: no", "Corked: yes"),
        ) as run:
            self.assertIs(detector.is_audio_playing(), False)
        self.assertEqual(run.call_count, 1)

    def test_mixed_corked_and_active_streams(self):
        detector = AudioActivityDetector(pactl="/usr/bin/pactl")
        with patch(
            "aw_watcher_afk.audio._run_pactl",
            side_effect=[CORKED_MIC + ACTIVE_MONITOR, DEVICES],
        ):
            self.assertIs(detector.is_microphone_in_use(), False)
        with patch(
            "aw_watcher_afk.audio._run_pactl",
            side_effect=[CORKED_MIC + ACTIVE_MIC, DEVICES],
        ):
            self.assertIs(detector.is_microphone_in_use(), True)

    def test_missing_or_unrecognized_cork_state_is_unknown(self):
        detector = AudioActivityDetector(pactl="/usr/bin/pactl")
        for output in (
            "garbage",
            "Source Output #5\n\tSource: 4\n",
            ACTIVE_MIC.replace("no", "maybe"),
        ):
            with (
                self.subTest(output=output),
                patch("aw_watcher_afk.audio._run_pactl", side_effect=[output, DEVICES]),
            ):
                self.assertIsNone(detector.is_microphone_in_use())

    def test_active_virtual_microphone_is_not_blanket_excluded(self):
        detector = AudioActivityDetector(pactl="/usr/bin/pactl")
        with patch(
            "aw_watcher_afk.audio._run_pactl",
            side_effect=[ACTIVE_MIC, "4\techo_cancel_source\tmodule-echo-cancel.c\n"],
        ):
            self.assertIs(detector.is_microphone_in_use(), True)

    def test_unavailable_without_pactl(self):
        with patch("aw_watcher_afk.audio._pactl_path", return_value=None):
            detector = AudioActivityDetector(pactl=None)
        self.assertFalse(detector.available())
        self.assertIsNone(detector.is_microphone_in_use())
        self.assertIsNone(detector.is_audio_playing())

    def test_microphone_in_use(self):
        detector = AudioActivityDetector(pactl="/usr/bin/pactl")
        with patch(
            "aw_watcher_afk.audio._run_pactl", side_effect=[ACTIVE_MIC, DEVICES]
        ) as run:
            self.assertIs(detector.is_microphone_in_use(), True)
        self.assertEqual(
            [c.args[1] for c in run.call_args_list], ["source-outputs", "sources"]
        )

    def test_microphone_monitor_only_is_not_in_use(self):
        detector = AudioActivityDetector(pactl="/usr/bin/pactl")
        with patch(
            "aw_watcher_afk.audio._run_pactl", side_effect=[ACTIVE_MONITOR, DEVICES]
        ):
            self.assertIs(detector.is_microphone_in_use(), False)

    def test_audio_playing(self):
        detector = AudioActivityDetector(pactl="/usr/bin/pactl")
        with patch(
            "aw_watcher_afk.audio._run_pactl", side_effect=[ACTIVE_PLAYBACK, DEVICES]
        ) as run:
            self.assertIs(detector.is_audio_playing(), True)
        self.assertEqual(
            [c.args[1] for c in run.call_args_list], ["sink-inputs", "sinks"]
        )

    def test_device_query_failure_is_unknown(self):
        detector = AudioActivityDetector(pactl="/usr/bin/pactl")
        with patch("aw_watcher_afk.audio._run_pactl", side_effect=[ACTIVE_MIC, None]):
            self.assertIsNone(detector.is_microphone_in_use())

    def test_missing_device_is_unknown(self):
        detector = AudioActivityDetector(pactl="/usr/bin/pactl")
        with patch("aw_watcher_afk.audio._run_pactl", side_effect=[ACTIVE_MIC, ""]):
            self.assertIsNone(detector.is_microphone_in_use())

    def test_no_streams_needs_no_device_query(self):
        detector = AudioActivityDetector(pactl="/usr/bin/pactl")
        with patch("aw_watcher_afk.audio._run_pactl", return_value="") as run:
            self.assertIs(detector.is_microphone_in_use(), False)
        self.assertEqual(run.call_count, 1)

    def test_query_failure_is_unknown(self):
        detector = AudioActivityDetector(pactl="/usr/bin/pactl")
        with patch("aw_watcher_afk.audio._run_pactl", return_value=None):
            self.assertIsNone(detector.is_microphone_in_use())


class SteppingDatetime(datetime):
    """datetime whose now() starts at NOW and advances one poll per call."""

    calls = 0
    # Extra seconds that pass (e.g. suspend) before the poll with this index.
    suspends: dict = {}

    @classmethod
    def now(cls, tz=None):
        cls.calls += 1
        suspended = sum(s for i, s in cls.suspends.items() if i < cls.calls)
        return NOW + timedelta(seconds=POLL_TIME * (cls.calls - 1) + suspended)


class MicLoopTests(unittest.TestCase):
    def make_watcher(self, detect_mic=True, detect_audio_playback=False):
        watcher = object.__new__(AFKWatcher)
        watcher.settings = SimpleNamespace(
            timeout=180,
            poll_time=POLL_TIME,
            detect_mic=detect_mic,
            detect_audio_playback=detect_audio_playback,
        )
        watcher._initial_ppid = os.getppid()
        return watcher

    def run_loop(
        self,
        samples,
        detect_mic=True,
        detect_audio_playback=False,
        suspends=None,
        mic_reader=None,
    ):
        """Drive heartbeat_loop over (seconds_since_input, locked, mic, playing).

        Playing is only consumed when detect_audio_playback is enabled.
        """
        SteppingDatetime.calls = 0
        SteppingDatetime.suspends = suspends or {}
        watcher = self.make_watcher(
            detect_mic=detect_mic, detect_audio_playback=detect_audio_playback
        )
        idle = [s[0] for s in samples] + [KeyboardInterrupt()]
        locked = [s[1] for s in samples]
        mic = [s[2] for s in samples]
        playing = [s[3] for s in samples]
        with ExitStack() as stack:
            stack.enter_context(patch("aw_watcher_afk.afk.datetime", SteppingDatetime))
            stack.enter_context(
                patch("aw_watcher_afk.afk.seconds_since_last_input", side_effect=idle)
            )
            stack.enter_context(
                patch("aw_watcher_afk.afk.is_screen_locked", side_effect=locked)
            )
            stack.enter_context(
                patch(
                    "aw_watcher_afk.afk.is_microphone_in_use",
                    side_effect=mic_reader or mic,
                )
            )
            stack.enter_context(
                patch("aw_watcher_afk.afk.is_audio_playing", side_effect=playing)
            )
            stack.enter_context(patch("aw_watcher_afk.afk.sleep"))
            ping = stack.enter_context(patch.object(watcher, "ping"))
            watcher.heartbeat_loop()
        return ping.call_args_list

    def test_corking_open_stream_ends_mic_presence_without_failure_grace(self):
        detector = AudioActivityDetector(pactl="/usr/bin/pactl")
        polls = iter([ACTIVE_MIC, CORKED_MIC])

        def pactl_result(argv, **kwargs):
            if argv[-1] == "sources":
                output = DEVICES
            else:
                output = next(polls)
                if "short" in argv:
                    output = MIC_STREAM  # Short output cannot expose the cork.
            return SimpleNamespace(returncode=0, stdout=output)

        with patch("aw_watcher_afk.audio.subprocess.run", side_effect=pactl_result):
            calls = self.run_loop(
                [(400.0, False, None, False), (405.0, False, None, False)],
                mic_reader=detector.is_microphone_in_use,
            )
        self.assertEqual([c.args[0] for c in calls], [False, False, True])
        self.assertEqual(
            calls[-1].kwargs["timestamp"], NOW + timedelta(seconds=5, milliseconds=1)
        )

    def test_mic_prevents_afk_after_idle_timeout(self):
        # Active call: no input for a long time, but the mic keeps us present.
        calls = self.run_loop([(10.0, False, True, False), (400.0, False, True, False)])

        self.assertTrue(all(not c.args[0] for c in calls))

    def test_heartbeat_not_backdated_when_mic_active_from_first_poll(self):
        # When the watcher starts not-AFK and the mic is already active (no
        # prior AFK->not-AFK transition that would set present_anchor), the
        # not-AFK heartbeat must not timestamp at last_input (seconds_since_input
        # in the past) but at mic_active_since (first seen active).
        # Regression: without the fix, poll 2 would emit timestamp=NOW+5s-400s.
        calls = self.run_loop([(10.0, False, True, False), (400.0, False, True, False)])
        # Second heartbeat must not predate the first poll (NOW).
        self.assertGreaterEqual(calls[1].kwargs["timestamp"], NOW)

    def test_mic_returns_from_afk_anchored_at_capture_start(self):
        # Idle timeout trips AFK, then the microphone is picked up.
        calls = self.run_loop(
            [(200.0, False, False, False), (205.0, False, True, False)]
        )

        self.assertEqual([c.args[0] for c in calls], [False, True, True, False])
        # The AFK interval must close at the moment capture started (NOW + 5s),
        # not back at last_input (NOW - 200s).
        self.assertEqual(calls[2].kwargs["timestamp"], NOW + timedelta(seconds=5))

    def test_simultaneous_input_and_mic_resume_at_earlier_input(self):
        calls = self.run_loop([
            (200.0, False, False, False),
            (2.0, False, True, False),
            (7.0, False, True, False),
        ])

        # Input at t=3 is earlier evidence than the first mic reading at t=5.
        resume_at = NOW + timedelta(seconds=3)
        self.assertEqual(calls[2].kwargs["timestamp"], resume_at)
        self.assertEqual(
            calls[3].kwargs["timestamp"], resume_at + timedelta(milliseconds=1)
        )
        self.assertEqual(calls[4].kwargs["timestamp"], calls[3].kwargs["timestamp"])
        self.assertEqual(
            calls[4].kwargs["timestamp"]
            + timedelta(seconds=calls[4].kwargs["duration"]),
            NOW + timedelta(seconds=10),
        )
        self.assert_events_do_not_overlap(calls)

    def test_heartbeats_while_mic_active_stay_anchored(self):
        calls = self.run_loop(
            [
                (200.0, False, False, False),
                (205.0, False, True, False),
                (210.0, False, True, False),
            ]
        )

        self.assertEqual([c.args[0] for c in calls], [False, True, True, False, False])
        # Preserve master's +1ms floor: the steady heartbeat must start at
        # the not-AFK transition event, not at the preceding AFK close ping.
        self.assertEqual(
            calls[4].kwargs["timestamp"], NOW + timedelta(seconds=5, milliseconds=1)
        )
        self.assertEqual(calls[4].kwargs["timestamp"], calls[3].kwargs["timestamp"])
        # Duration must still extend the call exactly to the current poll.
        self.assertEqual(calls[4].kwargs["duration"], 4.999)
        self.assertEqual(
            calls[4].kwargs["timestamp"]
            + timedelta(seconds=calls[4].kwargs["duration"]),
            NOW + timedelta(seconds=10),
        )

    def test_lock_immediately_after_mic_resume_starts_at_lock(self):
        calls = self.run_loop([
            (200.0, False, False, False),
            (205.0, False, True, False),
            (210.0, True, None, False),
        ])
        self.assertEqual(
            calls[-2].kwargs["timestamp"], NOW + timedelta(seconds=10)
        )
        self.assert_events_do_not_overlap(calls)

    def test_lock_after_mic_presence_ends_uses_last_input(self):
        for stopped in (False, None):
            with self.subTest(mic_reading=stopped):
                samples = [
                    (200.0, False, False, False),  # t=0: AFK
                    (205.0, False, True, False),   # t=5: call resumes presence
                ] + [
                    (0.0, False, stopped, False)  # work through stop/grace expiry
                    for _ in range(37)
                ] + [
                    (POLL_TIME * k, False, stopped, False)
                    for k in range(1, 36)
                ] + [(180.0, True, None, False)]  # auto-lock at idle timeout
                calls = self.run_loop(samples)

                # Last HID input was at t=190. The old call must not extend
                # presence across the subsequent 180 seconds of idle time.
                self.assertFalse(calls[-2].args[0])
                self.assertTrue(calls[-1].args[0])
                self.assertEqual(
                    calls[-2].kwargs["timestamp"], NOW + timedelta(seconds=190)
                )
                self.assertEqual(calls[-1].kwargs["duration"], 180)
                self.assert_events_do_not_overlap(calls)

    def test_lock_overrides_mic(self):
        # Locked while the mic is in use -> stays AFK; resumes on unlock.
        calls = self.run_loop([(90.0, True, True, False), (95.0, True, True, False)])

        self.assertEqual([c.args[0] for c in calls], [False, True, True])

    def test_unlock_with_mic_resumes_at_unlock(self):
        calls = self.run_loop([(90.0, True, True, False), (0.1, False, True, False)])

        self.assertEqual([c.args[0] for c in calls], [False, True, True, False])
        # Unlock resumes presence at unlock time, not during the locked spell.
        self.assertEqual(calls[2].kwargs["timestamp"], NOW + timedelta(seconds=5))

    def test_mic_disabled_still_goes_afk(self):
        calls = self.run_loop(
            [(10.0, False, True, False), (400.0, False, True, False)],
            detect_mic=False,
        )

        self.assertEqual([c.args[0] for c in calls], [False, False, True])

    def test_audio_playback_does_not_change_afk_state(self):
        calls = self.run_loop(
            [(200.0, False, False, True)],
            detect_mic=False,
            detect_audio_playback=True,
        )

        self.assertEqual([c.args[0] for c in calls], [False, True])

    def test_query_failure_preserves_mic_presence(self):
        # A failed pactl query (None) must not interrupt an active call.
        # The watcher must stay not-AFK even when one poll returns None.
        calls = self.run_loop(
            [
                (200.0, False, False, False),  # idle -> AFK
                (205.0, False, True, False),   # mic starts -> resume
                (210.0, False, None, False),   # query fails -> stays not-AFK
            ]
        )
        # No second AFK event should fire at t=10.
        self.assertEqual([c.args[0] for c in calls], [False, True, True, False, False])
        self.assertFalse(calls[-1].args[0])

    def test_prolonged_query_failure_expires_mic_presence(self):
        samples = [(200.0, False, True, False)] + [
            (200.0 + POLL_TIME * k, False, None, False) for k in range(1, 37)
        ]
        calls = self.run_loop(samples)

        # One idle timeout of unknown readings exhausts the grace period.
        self.assertTrue(calls[-1].args[0])
        self.assertEqual(
            calls[-1].kwargs["timestamp"],
            NOW + timedelta(seconds=175, milliseconds=1),
        )
        self.assert_events_do_not_overlap(calls)

    def test_successful_mic_query_refreshes_failure_grace(self):
        samples = [(200.0, False, True, False)] + [
            (200.0 + POLL_TIME * k, False, None, False) for k in range(1, 36)
        ] + [(380.0, False, True, False), (385.0, False, None, False)]
        calls = self.run_loop(samples)

        self.assertTrue(all(not c.args[0] for c in calls))
        self.assertEqual(
            calls[-1].kwargs["timestamp"]
            + timedelta(seconds=calls[-1].kwargs["duration"]),
            NOW + timedelta(seconds=185),
        )

    def test_mic_recovery_after_failure_expiry_starts_new_presence(self):
        samples = [(200.0, False, True, False)] + [
            (200.0 + POLL_TIME * k, False, None, False) for k in range(1, 38)
        ] + [(390.0, False, True, False)]
        calls = self.run_loop(samples)

        self.assertTrue(calls[-2].args[0])
        self.assertFalse(calls[-1].args[0])
        self.assertEqual(
            calls[-1].kwargs["timestamp"],
            NOW + timedelta(seconds=190, milliseconds=1),
        )
        self.assert_events_do_not_overlap(calls)

    def test_afk_start_anchored_at_now_when_call_ends_while_idle(self):
        # When the mic ends after the idle timeout has already passed, the new
        # AFK interval must start at detection time (NOW+10s), not at
        # last_input (NOW-200s), which would overlap the call's presence event.
        calls = self.run_loop(
            [
                (200.0, False, False, False),  # t=0: idle -> AFK
                (205.0, False, True, False),   # t=5: mic starts -> resume at t5
                (210.0, False, False, False),  # t=10: mic ends, still idle -> AFK
            ]
        )
        self.assertEqual(
            [c.args[0] for c in calls], [False, True, True, False, False, True]
        )
        # The second AFK transition (calls[5]) must anchor at NOW+10s, not at
        # last_input which predates the call.
        self.assertGreaterEqual(
            calls[5].kwargs["timestamp"],
            NOW + timedelta(seconds=10),
        )

    def test_mic_open_across_suspend_does_not_cover_it(self):
        # The stream survives a suspend and no wake input resets idle time.
        # Nobody observed that hour, so presence must restart on wake.
        calls = self.run_loop(
            [
                (1.0, False, True, False),
                (6.0, False, True, False),
                (3611.0, False, True, False),  # t=3610: first poll after wake
                (3616.0, False, True, False),
            ],
            suspends={2: 3600},
        )

        wake = NOW + timedelta(seconds=3610)
        self.assertEqual([c.args[0] for c in calls], [False] * 4)
        self.assertEqual(calls[2].kwargs["timestamp"], wake)
        self.assertEqual(calls[2].kwargs["duration"], 0)
        self.assertEqual(calls[3].kwargs["timestamp"], wake)
        self.assertEqual(calls[3].kwargs["duration"], 5)

    def test_afk_after_suspend_covers_it_despite_earlier_mic(self):
        # Call ended or screen locked on wake: AFK starts at the last observed
        # presence, as it does without the mic, not at wake time.
        for locked, mic in ((False, False), (False, None), (True, True)):
            with self.subTest(locked=locked, mic=mic):
                calls = self.run_loop(
                    [
                        (1.0, False, True, False),
                        (6.0, False, True, False),
                        (3611.0, locked, mic, False),
                    ],
                    suspends={2: 3600},
                )

                self.assertTrue(calls[-1].args[0])
                self.assertEqual(
                    calls[-2].kwargs["timestamp"], NOW + timedelta(seconds=5)
                )
                self.assertEqual(calls[-1].kwargs["duration"], 3605)
                self.assert_events_do_not_overlap(calls)

    def assert_events_do_not_overlap(self, calls):
        # Replay the pings through aw-server's heartbeat merge and check that
        # the stored events are ordered and disjoint (see aw-watcher-afk#61).
        pulsetime = timedelta(seconds=180 + POLL_TIME)
        events = []  # [afk, start, end]
        for c in calls:
            afk, ts = c.args[0], c.kwargs["timestamp"]
            end = ts + timedelta(seconds=c.kwargs.get("duration", 0))
            last = events[-1] if events else None
            if last and last[0] == afk and last[1] <= ts <= last[2] + pulsetime:
                last[2] = max(last[2], end)
            else:
                events.append([afk, ts, end])
        for prev, nxt in zip(events, events[1:]):
            self.assertGreaterEqual(nxt[1], prev[2], f"{prev} overlaps {nxt}")

    def test_idle_timeout_does_not_overlap_presence(self):
        # Default config (no mic): not-AFK heartbeats must stay at last_input,
        # or the not-AFK event extends past the AFK start at last_input.
        samples = [(10.0 + POLL_TIME * k, False, None, False) for k in range(36)]
        calls = self.run_loop(samples, detect_mic=False)

        self.assertTrue(calls[-1].args[0])
        self.assert_events_do_not_overlap(calls)

    def test_call_ending_before_timeout_does_not_overlap_later_afk(self):
        # Mic stops while idle is still below the timeout; AFK trips later.
        # The AFK interval must start after the call's presence, not at
        # last_input (which predates the call).
        samples = [(10.0, False, True, False)] + [
            (10.0 + POLL_TIME * k, False, False, False) for k in range(1, 36)
        ]
        calls = self.run_loop(samples)

        self.assertTrue(calls[-1].args[0])
        self.assert_events_do_not_overlap(calls)
        # AFK starts where the call was seen to end (t=5s).
        self.assertEqual(
            calls[-1].kwargs["timestamp"],
            NOW + timedelta(seconds=5, milliseconds=1),
        )

    def test_mic_sequences_do_not_overlap(self):
        for samples in (
            [(200.0, False, False, False), (205.0, False, True, False), (210.0, False, False, False)],
            [(10.0, False, True, False), (400.0, False, True, False), (405.0, False, False, False)],
            [(10.0, False, True, False), (15.0, True, None, False), (400.0, True, None, False)],
        ):
            with self.subTest(samples=samples):
                self.assert_events_do_not_overlap(self.run_loop(samples))


if __name__ == "__main__":
    unittest.main()
