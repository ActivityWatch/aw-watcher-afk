import ctypes
import logging
import os
import subprocess
from functools import lru_cache
from typing import Dict, List, Optional, Tuple

from Quartz.CoreGraphics import (
    CGEventSourceSecondsSinceLastEventType,
    CGSessionCopyCurrentDictionary,
    kCGAnyInputEventType,
    kCGEventSourceStateHIDSystemState,
)

from .media import Probe, ProcessInfo, foreground_holds_display_assertion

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


def _foreground_pid() -> int:
    from AppKit import NSWorkspace  # transitive dependency of pyobjc-framework-Quartz
    from Foundation import NSDate, NSRunLoop

    workspace = NSWorkspace.sharedWorkspace()
    # The CLI sleeps between probes instead of running a Cocoa event loop.
    # Deliver pending workspace activation notifications before reading focus.
    NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.01))
    app = workspace.frontmostApplication()
    if app is None:
        raise OSError("No frontmost application in this macOS session")
    return int(app.processIdentifier())


@lru_cache(maxsize=1)
def _assertions_function():
    import objc

    iokit = objc.loadBundle(
        "IOKit",
        {},
        bundle_path=objc.pathForFramework("/System/Library/Frameworks/IOKit.framework"),
    )
    namespace: dict = {}
    objc.loadBundleFunctions(
        iokit,
        namespace,
        [
            (
                "IOPMCopyAssertionsByProcess",
                b"io^@",
                "",
                # Copy returns a +1 CFDictionary through argument 0. Let the
                # bridge balance that reference when its proxy is released.
                {"arguments": {0: {"already_cfretained": True}}},
            )
        ],
    )
    return namespace["IOPMCopyAssertionsByProcess"]


def _assertions_by_pid() -> Dict[int, list]:
    status, assertions = _assertions_function()(None)
    if status != 0 or assertions is None:
        raise OSError(f"IOPMCopyAssertionsByProcess failed: {status}")
    return {int(pid): list(items) for pid, items in assertions.items()}


def _process_table() -> Dict[int, ProcessInfo]:
    out = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid=,uid=,comm="],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    ).stdout
    table = {}
    for line in out.splitlines():
        pid, ppid, uid, comm = line.split(None, 3)
        name = os.path.basename(comm.strip())
        table[int(pid)] = ProcessInfo(int(ppid), name, int(uid))
    return table


def frontmost_app_keeps_display_awake() -> bool:
    """True if the frontmost app (or a direct child) holds a display-sleep
    assertion, i.e. is playing video or on a call.

    Raises on any API failure; the caller falls back to ordinary idle detection.
    """
    # The assertions are system-wide. With fast user switching, a video left
    # playing in a session behind another one doesn't count.
    if not _on_console():
        return False
    return foreground_holds_display_assertion(
        _assertions_by_pid(), _foreground_pid(), _process_table()
    )


class _AudioProperty(ctypes.Structure):
    _fields_ = [
        ("selector", ctypes.c_uint32),
        ("scope", ctypes.c_uint32),
        ("element", ctypes.c_uint32),
    ]


_AUDIO_SYSTEM_OBJECT = 1


@lru_cache(maxsize=1)
def _coreaudio():
    lib = ctypes.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
    head = [ctypes.c_uint32, ctypes.POINTER(_AudioProperty)]
    qualifier = [ctypes.c_uint32, ctypes.c_void_p]
    size = [ctypes.POINTER(ctypes.c_uint32)]
    lib.AudioObjectHasProperty.argtypes = head
    lib.AudioObjectHasProperty.restype = ctypes.c_ubyte
    lib.AudioObjectGetPropertyDataSize.argtypes = head + qualifier + size
    lib.AudioObjectGetPropertyData.argtypes = (
        head + qualifier + size + [ctypes.c_void_p]
    )
    return lib


def _audio_property(selector: bytes) -> _AudioProperty:
    return _AudioProperty(
        int.from_bytes(selector, "big"), int.from_bytes(b"glob", "big"), 0
    )


def _audio_uint32s(obj: int, selector: bytes) -> List[int]:
    """Read a CoreAudio property that is one or more 32-bit integers."""
    lib, prop = _coreaudio(), _audio_property(selector)
    size = ctypes.c_uint32()
    status = lib.AudioObjectGetPropertyDataSize(
        obj, ctypes.byref(prop), 0, None, ctypes.byref(size)
    )
    if status == 0:
        data = (ctypes.c_uint32 * (size.value // 4))()
        status = lib.AudioObjectGetPropertyData(
            obj, ctypes.byref(prop), 0, None, ctypes.byref(size), data
        )
    if status != 0:
        raise OSError(f"CoreAudio property {selector!r} failed: {status}")
    return list(data[: size.value // 4])


def _recording_pids() -> Optional[List[int]]:
    """Processes that record sound now, or None before macOS 14.2, which can't
    tell a microphone in use from a headset that only plays."""
    prop = _audio_property(b"prs#")
    if not _coreaudio().AudioObjectHasProperty(
        _AUDIO_SYSTEM_OBJECT, ctypes.byref(prop)
    ):
        return None
    pids = []
    for process in _audio_uint32s(_AUDIO_SYSTEM_OBJECT, b"prs#"):
        try:
            if any(_audio_uint32s(process, b"piri")):
                pids += _audio_uint32s(process, b"ppid")
        except OSError:
            continue  # ended since it was listed
    return pids


# Listens for "Hey Siri" all the time.
_ALWAYS_LISTENING = frozenset({"corespeechd"})


def is_microphone_in_use() -> Optional[bool]:
    """True while a program records from the microphone. Reads only which
    processes record, so macOS asks for no permission."""
    # CoreAudio sees every user's programs. With fast user switching, neither a
    # call in a session behind another one nor another user's call counts.
    if not _on_console():
        return False
    pids = _recording_pids()
    if not pids:
        return None if pids is None else False
    processes = _process_table()
    return any(
        pid in processes
        and processes[pid].uid == os.getuid()  # type: ignore[attr-defined]
        and processes[pid].name not in _ALWAYS_LISTENING
        for pid in pids
    )


MEDIA_PROBES: Tuple[Probe, ...] = (
    frontmost_app_keeps_display_awake,
    is_microphone_in_use,
)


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
