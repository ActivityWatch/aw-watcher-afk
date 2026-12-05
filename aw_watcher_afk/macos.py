import ctypes
import logging
from typing import Optional

from Quartz.CoreGraphics import (
    CGEventSourceSecondsSinceLastEventType,
    CGSessionCopyCurrentDictionary,
    kCGAnyInputEventType,
    kCGEventSourceStateHIDSystemState,
)

logger = logging.getLogger(__name__)


def is_screen_locked() -> bool:
    """Return True if the macOS screen/session is locked.

    Uses the CGSSessionScreenIsLocked key from the current CoreGraphics
    session dictionary. That key is only present when the screen is locked
    (e.g. loginwindow after Cmd-Ctrl-Q or after the lock delay).
    """
    session = CGSessionCopyCurrentDictionary()
    if not session:
        return False
    return bool(session.get("CGSSessionScreenIsLocked", False))


def _on_console() -> bool:
    """Return False if this session is known not to be on the console.

    That is the case for a fast-user-switching session while another user
    is in front, and possibly for a remote (Screen Sharing) session. A
    missing session or key counts as on the console.
    """
    session = CGSessionCopyCurrentDictionary()
    if not session:
        return True
    return bool(session.get("kCGSSessionOnConsoleKey", True))


class _IOKitIdle:
    """Read IOHIDSystem's HIDIdleTime (nanoseconds since the last HID input).

    This is the idle time macOS itself uses for display sleep. It is
    system-wide and kept tracking input when the CoreGraphics HID-state
    counter froze (see seconds_since_last_input).
    """

    kCFStringEncodingUTF8 = 0x08000100
    kCFNumberSInt64Type = 4

    def __init__(self) -> None:
        iokit = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/IOKit.framework/IOKit"
        )
        cf = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        )
        iokit.IOServiceMatching.restype = ctypes.c_void_p
        iokit.IOServiceMatching.argtypes = [ctypes.c_char_p]
        iokit.IOServiceGetMatchingService.restype = ctypes.c_uint32
        iokit.IOServiceGetMatchingService.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        iokit.IORegistryEntryCreateCFProperty.restype = ctypes.c_void_p
        iokit.IORegistryEntryCreateCFProperty.argtypes = [
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        iokit.IOObjectRelease.argtypes = [ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_uint32,
        ]
        cf.CFGetTypeID.restype = ctypes.c_ulong
        cf.CFGetTypeID.argtypes = [ctypes.c_void_p]
        cf.CFNumberGetTypeID.restype = ctypes.c_ulong
        cf.CFNumberGetValue.restype = ctypes.c_bool
        cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        self._iokit, self._cf = iokit, cf
        self._key = cf.CFStringCreateWithCString(
            None, b"HIDIdleTime", self.kCFStringEncodingUTF8
        )

    def seconds(self) -> Optional[float]:
        iokit, cf = self._iokit, self._cf
        # IOServiceGetMatchingService consumes the matching dictionary.
        service = iokit.IOServiceGetMatchingService(
            0, iokit.IOServiceMatching(b"IOHIDSystem")
        )
        if not service:
            return None
        try:
            prop = iokit.IORegistryEntryCreateCFProperty(service, self._key, None, 0)
        finally:
            iokit.IOObjectRelease(service)
        if not prop:
            return None
        try:
            if cf.CFGetTypeID(prop) != cf.CFNumberGetTypeID():
                return None
            value = ctypes.c_int64()
            if not cf.CFNumberGetValue(
                prop, self.kCFNumberSInt64Type, ctypes.byref(value)
            ):
                return None
            return value.value / 1e9
        finally:
            cf.CFRelease(prop)


_iokit_idle: Optional[_IOKitIdle] = None
_iokit_failed = False
_warned_stale = False


def _hid_idle_seconds() -> Optional[float]:
    """HIDIdleTime in seconds, or None if IOKit can't provide it."""
    global _iokit_idle, _iokit_failed
    if _iokit_failed:
        return None
    try:
        if _iokit_idle is None:
            _iokit_idle = _IOKitIdle()
        return _iokit_idle.seconds()
    except (OSError, AttributeError):
        logger.exception("Reading HIDIdleTime from IOKit failed; not retrying")
        _iokit_failed = True
        return None


def seconds_since_last_input() -> float:
    """Seconds since the last keyboard/mouse input.

    The CoreGraphics HID-state counter can stop updating: it was seen
    frozen from the moment a second user logged in (fast user switching),
    and it stayed frozen after switching back and even after that user
    logged out. It then reports an ever-growing idle time and the user is
    AFK permanently. HIDIdleTime keeps counting real input, so take the
    smaller of the two. Where CoreGraphics works this changes nothing
    (both track the same input); where it is stuck, HIDIdleTime takes over.

    HIDIdleTime is system-wide, so it is only used while this session is
    on the console. Otherwise (another user is in front, or a remote
    session) it would count someone else's input, and the CoreGraphics
    value is returned as before.
    """
    global _warned_stale
    cg = CGEventSourceSecondsSinceLastEventType(
        kCGEventSourceStateHIDSystemState, kCGAnyInputEventType
    )
    if not _on_console():
        return cg
    hid = _hid_idle_seconds()
    if hid is None:
        return cg
    if not _warned_stale and cg - hid > 600:
        logger.warning(
            "CoreGraphics idle time (%.0fs) is far behind IOKit HIDIdleTime "
            "(%.0fs); using HIDIdleTime",
            cg,
            hid,
        )
        _warned_stale = True
    return min(cg, hid)


if __name__ == "__main__":
    from time import sleep

    while True:
        sleep(1)
        cg = CGEventSourceSecondsSinceLastEventType(
            kCGEventSourceStateHIDSystemState, kCGAnyInputEventType
        )
        print(
            f"idle={seconds_since_last_input():.1f} cg={cg:.1f} "
            f"hid={_hid_idle_seconds()} console={_on_console()} "
            f"locked={is_screen_locked()}"
        )
