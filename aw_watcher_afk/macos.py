import os
import subprocess
from functools import lru_cache
from typing import Dict

from Quartz.CoreGraphics import (
    CGEventSourceSecondsSinceLastEventType,
    CGSessionCopyCurrentDictionary,
    kCGAnyInputEventType,
    kCGEventSourceStateHIDSystemState,
)

from .media import ProcessInfo, foreground_holds_display_assertion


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
                None,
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


def seconds_since_last_input() -> float:
    return CGEventSourceSecondsSinceLastEventType(
        kCGEventSourceStateHIDSystemState, kCGAnyInputEventType
    )


if __name__ == "__main__":
    from time import sleep

    while True:
        sleep(1)
        print(seconds_since_last_input(), is_screen_locked())
