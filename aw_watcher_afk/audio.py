"""Best-effort detection of microphone capture and audio playback.

Linux only, built on PulseAudio/PipeWire's ``pactl`` when it is available.
Only stream *metadata* is read (which sources/sinks have an active stream);
no audio content is ever accessed.

The two signals are deliberately kept separate because they have very
different strengths:

* **Microphone in use** (an active call) is a strong signal that the user is
  present, and a candidate for extending the not-AFK state.
* **Audio output playing** is a weak signal (it may be background music), so
  it is reported but does not override the AFK state by default.

Every ``is_*`` method returns ``None`` when the query cannot be performed
(not Linux, no ``pactl``, or the command failed) so callers can fail safe.
"""

import logging
import os
import platform
import shutil
import subprocess
from typing import List, Optional

logger = logging.getLogger(__name__)

# A hung pactl must never stall the watcher's poll loop.
_QUERY_TIMEOUT = 2.0


def _pactl_path() -> Optional[str]:
    if platform.system() != "Linux":
        return None
    return shutil.which("pactl")


def _parse_stream_targets(output: str, devices: str = "") -> List[str]:
    """Resolve short stream rows against short source/sink device rows.

    Streams contain index, device index, client index, driver and sample spec.
    Devices contain index, name, driver and sample spec. An unresolved device
    is returned as an empty target, so callers can report unknown rather than
    mistaking the stream driver for a microphone device name.
    """
    names = {}
    for row in devices.splitlines():
        columns = row.split("\t")
        if len(columns) >= 2:
            names[columns[0]] = columns[1]
    targets: List[str] = []
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        fields = line.split("\t")
        targets.append(names.get(fields[1], "") if len(fields) >= 2 else "")
    return targets


def _has_non_monitor_stream(output: str, devices: str = "") -> Optional[bool]:
    """True if any stream targets a device that is not a monitor.

    Monitor sources/sinks (e.g. ``alsa_output....monitor``) represent system
    audio capture, not the microphone or real playback, so they must not be
    counted as user activity.
    """
    targets = _parse_stream_targets(output, devices)
    if any(target and ".monitor" not in target for target in targets):
        return True
    if any(not target for target in targets):
        return None
    return False


def _active_stream_targets(output: str, devices: str, kind: str) -> Optional[bool]:
    """Filter verbose stream rows by Corked before resolving device indices.

    pactl's short format has no cork state. Missing/unrecognized metadata is
    unknown, never positive activity evidence. Device lookup remains a separate
    query; an index disappearing between queries is likewise unknown.
    """
    header = "Source Output #" if kind == "source-outputs" else "Sink Input #"
    device_field = "Source:" if kind == "source-outputs" else "Sink:"
    targets = []
    unknown = False
    for block in output.split(header):
        if not block.strip():
            continue
        device = None
        corked = None
        for line in block.splitlines():
            line = line.strip()
            if line.startswith(device_field):
                device = line.split(":", 1)[1].strip()
            elif line.startswith("Corked:"):
                corked = line.split(":", 1)[1].strip()
        if corked == "yes":
            continue
        if corked != "no" or not device or not device.isdecimal():
            unknown = True
            continue
        targets.append("0\t" + device)
    active = _has_non_monitor_stream("\n".join(targets), devices)
    if active is True:
        return True
    return None if unknown or active is None else False


def _run_pactl(pactl: str, kind: str) -> Optional[str]:
    try:
        result = subprocess.run(
            [pactl, "list", *(["short"] if kind in ("sources", "sinks") else []), kind],
            env={**os.environ, "LC_ALL": "C"},
            capture_output=True,
            text=True,
            # Client metadata need not match the watcher's locale. Only ASCII
            # state fields matter; tolerate undecodable property/diagnostic bytes.
            encoding="utf-8",
            errors="replace",
            timeout=_QUERY_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        logger.debug("pactl %s query failed", kind, exc_info=True)
        return None
    if result.returncode != 0:
        logger.debug("pactl %s exited with %s", kind, result.returncode)
        return None
    return result.stdout


class AudioActivityDetector:
    """Queries ``pactl`` for active capture/playback streams.

    A ``pactl`` path can be injected for testing; otherwise it is resolved
    from ``$PATH`` on Linux.
    """

    def __init__(self, pactl: Optional[str] = None):
        self._pactl = pactl if pactl is not None else _pactl_path()

    def available(self) -> bool:
        return self._pactl is not None

    def _query(self, kind: str) -> Optional[str]:
        if self._pactl is None:
            return None
        return _run_pactl(self._pactl, kind)

    def is_microphone_in_use(self) -> Optional[bool]:
        """True while a non-monitor source has an active recording stream."""
        output = self._query("source-outputs")
        if output is None:
            return None
        if not output.strip():
            return False
        # Corked-only snapshots are a confirmed stop, even without device data.
        if _active_stream_targets(output, "", "source-outputs") is False:
            return False
        sources = self._query("sources")
        if sources is None:
            return None
        return _active_stream_targets(output, sources, "source-outputs")

    def is_audio_playing(self) -> Optional[bool]:
        """True while a non-monitor sink has an active playback stream."""
        output = self._query("sink-inputs")
        if output is None:
            return None
        if not output.strip():
            return False
        if _active_stream_targets(output, "", "sink-inputs") is False:
            return False
        sinks = self._query("sinks")
        if sinks is None:
            return None
        return _active_stream_targets(output, sinks, "sink-inputs")


_detector = AudioActivityDetector()


def is_microphone_in_use() -> Optional[bool]:
    return _detector.is_microphone_in_use()


def is_audio_playing() -> Optional[bool]:
    return _detector.is_audio_playing()
