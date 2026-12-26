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
        ["ps", "-A", "-o", "pid=,ppid=,comm="],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    ).stdout
    table = {}
    for line in out.splitlines():
        pid, ppid, comm = line.split(None, 2)
        table[int(pid)] = ProcessInfo(int(ppid), os.path.basename(comm.strip()))
    return table


def frontmost_app_keeps_display_awake() -> bool:
    """True if the frontmost app (or a direct child) holds a display-sleep
    assertion, i.e. is playing video or on a call.

    Raises on any API failure; the caller falls back to ordinary idle detection.
    """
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
    # CoreAudio sees every user's programs; those of a user in front of this
    # session (fast user switching) are not this user's call.
    if not _on_console():
        return False
    pids = _recording_pids()
    if not pids:
        return None if pids is None else False
    processes = _process_table()
    return any(
        pid in processes and processes[pid].name not in _ALWAYS_LISTENING
        for pid in pids
    )


MEDIA_PROBES: Tuple[Probe, ...] = (
    frontmost_app_keeps_display_awake,
    is_microphone_in_use,
)


def seconds_since_last_input() -> float:
    return CGEventSourceSecondsSinceLastEventType(
        kCGEventSourceStateHIDSystemState, kCGAnyInputEventType
    )


if __name__ == "__main__":
    from time import sleep

    while True:
        sleep(1)
        print(seconds_since_last_input(), is_screen_locked())
