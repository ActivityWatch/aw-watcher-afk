"""Opt-in detection of video and calls, which count as being present.

Platform-independent logic only: each platform module lists its probes in
``MEDIA_PROBES``, so this module is importable (and testable) anywhere.
"""

import logging
import time
from typing import Callable, Iterable, Mapping, Optional

logger = logging.getLogger(__name__)

# True: a video or call was seen. None: this source cannot tell.
Probe = Callable[[], Optional[bool]]

# Assertion types that keep the *display* awake. "UserIsActive" is deliberately
# absent: it is asserted by ordinary input and says nothing about media.
DISPLAY_ASSERTION_TYPES = frozenset(
    {"PreventUserIdleDisplaySleep", "NoDisplaySleepAssertion"}
)

# Holders that assert display wake without playing media for the user.
EXCLUDED_HOLDERS = frozenset({"caffeinate", "runningboardd", "WindowServer"})

# Idle time after which a media probe is worth its cost.
PROBE_AFTER_SECONDS = 60.0
# How long a probe result is trusted.
CACHE_SECONDS = 15.0


class ProcessInfo:
    """Parent pid, executable name and owner of one process."""

    def __init__(self, ppid: int, name: str, uid: Optional[int] = None):
        self.ppid = ppid
        self.name = name
        self.uid = uid


def _is_enabled_display_assertion(assertion: Mapping) -> bool:
    # IOKit's kIOPMAssertionLevelOn is 255 (Off is 0), so any non-zero level
    # means the assertion is held; do not compare against a single value.
    return (
        assertion.get("AssertType") in DISPLAY_ASSERTION_TYPES
        and assertion.get("AssertLevel", 0) > 0
    )


def foreground_holds_display_assertion(
    assertions_by_pid: Mapping[int, Iterable[Mapping]],
    foreground_pid: int,
    processes: Mapping[int, ProcessInfo],
) -> bool:
    """True if the foreground app, or a direct child of it, holds an enabled
    display-sleep assertion.

    Only the *holder* of the assertion counts (the key of
    ``IOPMCopyAssertionsByProcess``). ``AssertionOnBehalfOfPID`` is ignored, and
    grandchildren are not followed, so a background process that asserts on
    behalf of the foreground app cannot make it look like it is playing media.
    """
    for pid, assertions in assertions_by_pid.items():
        if pid != foreground_pid:
            info = processes.get(pid)
            if info is None or info.ppid != foreground_pid:
                continue
        info = processes.get(pid)
        if info is not None and info.name in EXCLUDED_HOLDERS:
            continue
        if any(_is_enabled_display_assertion(a) for a in assertions):
            return True
    return False


def any_probe(probes: Iterable[Probe]) -> Callable[[], bool]:
    """One probe out of several. One that fails must not hide another that sees
    something, so its error is only raised if none does."""
    probes = tuple(probes)

    def probe() -> bool:
        error: Optional[Exception] = None
        for single in probes:
            try:
                if single():
                    return True
            except Exception as e:
                error = error or e
        if error is not None:
            raise error
        return False

    return probe


class MediaPresence:
    """Rate-limited, failure-tolerant wrapper around a media probe.

    ``probe`` returns True/False, or raises/returns None when it cannot tell
    (treated as "no media", so ordinary idle detection decides).
    """

    def __init__(
        self,
        probe: Probe,
        timeout: float,
        probe_after: float = PROBE_AFTER_SECONDS,
        cache_seconds: float = CACHE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._probe = probe
        # A short AFK timeout must still be probed *before* it expires, so the
        # threshold never exceeds the timeout.
        self.probe_after = max(0.0, min(probe_after, timeout / 2))
        # A cached positive reports the age of its probe, which must stay well
        # below the timeout or continuous playback would look idle between probes.
        self.cache_seconds = min(cache_seconds, timeout / 2)
        self._clock = clock
        self._cached: Optional[bool] = None
        self._cached_at = 0.0
        self._probe_failed = False

    def reset(self) -> None:
        """Forget any cached result (e.g. when the screen locks)."""
        self._cached = None

    def seconds_since_seen(self, idle_seconds: float) -> Optional[float]:
        """Seconds since media was last actually observed, or None if not playing.

        A cached positive result reports the age of the probe that saw it, so a
        stale cache never extends presence past what was really observed.
        """
        if idle_seconds < self.probe_after:
            return None
        now = self._clock()
        if self._cached is None or now - self._cached_at >= self.cache_seconds:
            try:
                result = bool(self._probe())
                self._probe_failed = False
            except Exception:
                if not self._probe_failed:
                    logger.exception("media probe failed; using ordinary idle detection")
                else:
                    logger.debug(
                        "media probe still failing; using ordinary idle detection"
                    )
                self._probe_failed = True
                result = False
            self._cached, self._cached_at = result, now
        return now - self._cached_at if self._cached else None
