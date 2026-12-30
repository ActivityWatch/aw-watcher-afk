import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aw_watcher_afk.audio import (
    AudioActivityDetector,
    _has_non_monitor_stream,
    host_env,
    _parse_stream_targets,
)

# Short stream rows contain numeric device indices, not device names.
MIC_STREAM = "5\t4\t22\tprotocol-native.c\ts16le 2ch 44100Hz\n"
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
                ")\n"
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
                    "assert detector.is_microphone_in_use() is True;",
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

    def test_the_level_meter_of_a_volume_mixer_is_no_call(self):
        detector = AudioActivityDetector(pactl="/usr/bin/pactl")
        for meter in (
            ACTIVE_MIC + "\tResample method: peaks\n",  # PulseAudio
            ACTIVE_MIC + '\tProperties:\n\t\tresample.peaks = "true"\n',  # PipeWire
        ):
            with patch(
                "aw_watcher_afk.audio._run_pactl", side_effect=[meter, DEVICES]
            ):
                self.assertIs(detector.is_microphone_in_use(), False)
            with patch(
                "aw_watcher_afk.audio._run_pactl",
                side_effect=[meter + ACTIVE_MIC, DEVICES],
            ):
                self.assertIs(detector.is_microphone_in_use(), True)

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
            with self.subTest(output=output), patch(
                "aw_watcher_afk.audio._run_pactl", side_effect=[output, DEVICES]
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


class PactlEnvTests(unittest.TestCase):
    def test_c_locale_and_unpackaged_library_path_kept(self):
        with patch.dict("os.environ", {"LD_LIBRARY_PATH": "/opt/lib"}, clear=True), patch.object(
            sys, "frozen", False, create=True
        ):
            self.assertEqual(
                host_env(), {"LD_LIBRARY_PATH": "/opt/lib", "LC_ALL": "C"}
            )

    def test_packaged_watcher_started_by_aw_qt_uses_neither_bundle(self):
        env = {"LD_LIBRARY_PATH": "/tmp/_MEI1", "LD_LIBRARY_PATH_ORIG": "/tmp/_MEI0"}
        with patch.dict("os.environ", env, clear=True), patch.object(
            sys, "frozen", True, create=True
        ):
            self.assertEqual(host_env(), {"LC_ALL": "C"})

    def test_packaged_watcher_drops_a_library_path_it_set_itself(self):
        with patch.dict("os.environ", {"LD_LIBRARY_PATH": "/tmp/_MEI1"}, clear=True), patch.object(
            sys, "frozen", True, create=True
        ):
            self.assertEqual(host_env(), {"LC_ALL": "C"})


if __name__ == "__main__":
    unittest.main()
