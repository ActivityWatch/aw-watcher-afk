import ctypes
import logging
import sys
import time
from ctypes import POINTER, Structure, c_ulonglong
from ctypes.wintypes import BOOL, DWORD, HANDLE, LPVOID, UINT
from typing import TYPE_CHECKING, Iterator, Optional, Set, Tuple

if TYPE_CHECKING:  # so that this file still runs on its own
    from .media import Probe

ULONGLONG = c_ulonglong

# How far dwTime may lead the sampled tick and still count as fresh input.
# The observed lead is one ~15.6 ms timer tick; a minute leaves ample margin.
_MAX_INPUT_AHEAD_MS = 60_000

# Tick of the most recent input seen so far, on the GetTickCount64 scale.
_latest_input_tick: Optional[int] = None

logger = logging.getLogger(__name__)

# Names of the lock checks that have failed, so a lasting failure logs only once
# and doesn't hide a failure of the other check.
_failed_lock_checks: Set[str] = set()


class LastInputInfo(Structure):
    _fields_ = [("cbSize", UINT), ("dwTime", DWORD)]


def _getLastInputTick() -> int:
    prototype = ctypes.WINFUNCTYPE(BOOL, POINTER(LastInputInfo))  # type: ignore[attr-defined]
    paramflags = ((1, "lastinputinfo"),)
    c_GetLastInputInfo = prototype(("GetLastInputInfo", ctypes.windll.user32), paramflags)  # type: ignore

    lastinput = LastInputInfo()
    lastinput.cbSize = ctypes.sizeof(LastInputInfo)
    if 0 == c_GetLastInputInfo(lastinput):
        raise OSError("GetLastInputInfo failed")
    return lastinput.dwTime


def _getTickCount64() -> int:
    """Use GetTickCount64 to avoid 32-bit overflow after ~49.7 days of uptime."""
    prototype = ctypes.WINFUNCTYPE(ULONGLONG)  # type: ignore[attr-defined]
    paramflags = ()
    c_GetTickCount64 = prototype(("GetTickCount64", ctypes.windll.kernel32), paramflags)  # type: ignore
    return c_GetTickCount64()


def is_screen_locked() -> bool:
    """Whether Windows says the session is locked, or a secure desktop has the input.

    The desktop alone is not enough: the lock screen with clock and picture
    (LockApp.exe) is a window on the Default desktop. Winlogon only takes over
    when somebody goes on to the sign-in prompt.

    Any error answers 'not locked', so ordinary idle detection stays in charge:
    afk.py does not catch errors from this call, and one would end the watcher.
    """
    for check in (_session_is_locked, _input_desktop_is_locked):
        try:
            if check():
                return True
        except Exception:
            if check.__name__ not in _failed_lock_checks:
                _failed_lock_checks.add(check.__name__)
                logger.exception("Screen lock check failed: %s", check.__name__)
    return False


class _SessionInfoEx(Structure):
    # The start of WTSINFOEXW. Its union holds 64-bit times, so it begins at byte 8.
    _fields_ = [
        ("Level", ctypes.c_uint32),
        ("_padding", ctypes.c_uint32),
        ("SessionId", ctypes.c_uint32),
        ("SessionState", ctypes.c_int),
        ("SessionFlags", ctypes.c_int32),
    ]


def _session_is_locked() -> bool:
    """Ask Windows for the lock state of this session (Windows 8 and later)."""
    # Windows 7 reports locked and unlocked the wrong way round. Its lock screen is
    # on the Winlogon desktop, so the other check notices it.
    if sys.getwindowsversion()[:2] < (6, 2):  # type: ignore[attr-defined]
        return False

    wtsapi32 = ctypes.WinDLL("wtsapi32")  # type: ignore[attr-defined]
    wtsapi32.WTSQuerySessionInformationW.argtypes = [
        HANDLE,
        DWORD,
        ctypes.c_int,
        POINTER(LPVOID),
        POINTER(DWORD),
    ]
    wtsapi32.WTSQuerySessionInformationW.restype = BOOL
    wtsapi32.WTSFreeMemory.argtypes = [LPVOID]
    wtsapi32.WTSFreeMemory.restype = None

    buffer, size = LPVOID(), DWORD()
    # This server, WTS_CURRENT_SESSION, WTSSessionInfoEx
    if not wtsapi32.WTSQuerySessionInformationW(
        None, 0xFFFFFFFF, 25, ctypes.byref(buffer), ctypes.byref(size)
    ):
        return False
    try:
        if not buffer.value or size.value < ctypes.sizeof(_SessionInfoEx):
            return False
        info = _SessionInfoEx.from_address(buffer.value)
        # WTS_SESSIONSTATE_LOCK is 0, UNLOCK is 1, UNKNOWN is -1
        return info.Level == 1 and info.SessionFlags == 0
    finally:
        wtsapi32.WTSFreeMemory(buffer)


def _input_desktop_is_locked() -> bool:
    # use_last_error preserves the failing call's error for ctypes.get_last_error.
    user32 = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined]
    user32.OpenInputDesktop.argtypes = [DWORD, BOOL, DWORD]
    user32.OpenInputDesktop.restype = HANDLE
    user32.GetUserObjectInformationW.argtypes = [
        HANDLE,
        ctypes.c_int,
        LPVOID,
        DWORD,
        POINTER(DWORD),
    ]
    user32.GetUserObjectInformationW.restype = BOOL
    user32.CloseDesktop.argtypes = [HANDLE]
    user32.CloseDesktop.restype = BOOL

    # DESKTOP_READOBJECTS only; never switch or attach this thread to a desktop.
    desktop = user32.OpenInputDesktop(0, False, 0x0001)
    if not desktop:
        return ctypes.get_last_error() == 5  # type: ignore[attr-defined]  # ERROR_ACCESS_DENIED
    try:
        # UOI_NAME reports its required buffer size in bytes, including the NUL.
        needed = DWORD()
        user32.GetUserObjectInformationW(desktop, 2, None, 0, ctypes.byref(needed))
        error = ctypes.get_last_error()  # type: ignore[attr-defined]
        if error != 122 or not needed.value:  # ERROR_INSUFFICIENT_BUFFER
            return error == 5
        name = ctypes.create_unicode_buffer(
            needed.value // ctypes.sizeof(ctypes.c_wchar)
        )
        if not user32.GetUserObjectInformationW(
            desktop, 2, name, ctypes.sizeof(name), ctypes.byref(needed)
        ):
            # Access can change while locking. Other errors leave ordinary idle
            # detection in charge, rather than crashing the heartbeat loop.
            return ctypes.get_last_error() == 5  # type: ignore[attr-defined]
        return bool(name.value) and name.value.casefold() != "default"
    finally:
        user32.CloseDesktop(desktop)


def seconds_since_last_input() -> float:
    global _latest_input_tick

    # Read the last-input tick before the current tick, so input arriving
    # between the two reads can't put dwTime ahead of the sampled tick.
    last_input_tick = _getLastInputTick()  # 32-bit DWORD from GetLastInputInfo
    tick_count = _getTickCount64()

    # GetLastInputInfo returns a 32-bit DWORD tick count that wraps at 2^32 ms,
    # while GetTickCount64 is 64-bit. Subtracting modulo 2^32 handles the wrap.
    diff_ms = ((tick_count & 0xFFFFFFFF) - last_input_tick) & 0xFFFFFFFF

    # A difference just below 2^32 means dwTime is slightly ahead of the tick,
    # not ~49.7 days old. Treating it as a wrap would emit an AFK event starting
    # weeks in the past, so report fresh input instead. Only a small margin is
    # treated this way: longer idle periods (even past 2^31 ms, ~24.9 days) are
    # real. dwTime is 32 bits, so idle times within the margin of 2^32 ms are
    # indistinguishable from input ahead of the tick anyway.
    if 0x100000000 - diff_ms <= _MAX_INPUT_AHEAD_MS:
        diff_ms = 0

    # dwTime can also go back: it "is not guaranteed to be incremental", for one
    # because programs that send input (SendInput) may supply their own time.
    # Input we have already seen did happen, so never report a longer idle time
    # than that allows. Otherwise a single such sample would turn the whole
    # not-afk period before it into AFK (see aw-watcher-afk#61).
    last_input_tick_64 = tick_count - diff_ms
    if _latest_input_tick is None or last_input_tick_64 > _latest_input_tick:
        _latest_input_tick = last_input_tick_64

    return (tick_count - _latest_input_tick) / 1000


def app_keeps_display_on() -> bool:
    """True while any program asks Windows to keep the display on, as video
    players, browsers showing a video and call apps do.

    Needs no admin rights, unlike `powercfg /requests`, but doesn't say which
    program asks. Playing only sound asks for the system, not the display.
    """
    SystemExecutionState = 16
    ES_DISPLAY_REQUIRED = 0x2
    state = DWORD()
    status = ctypes.windll.powrprof.CallNtPowerInformation(  # type: ignore[attr-defined]
        SystemExecutionState, None, 0, ctypes.byref(state), ctypes.sizeof(state)
    )
    if status != 0:
        raise OSError(f"CallNtPowerInformation failed: {status:#x}")
    return bool(state.value & ES_DISPLAY_REQUIRED)


_MICROPHONE_KEY = (
    r"Software\Microsoft\Windows\CurrentVersion"
    r"\CapabilityAccessManager\ConsentStore\microphone"
)


def _microphone_uses(path: str = _MICROPHONE_KEY) -> Iterator[Tuple[int, int]]:
    """(start, stop) of each program's last microphone use, as Windows records
    it for its privacy settings. The stop is 0 while the use lasts."""
    import winreg

    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, path)  # type: ignore[attr-defined]
    except FileNotFoundError:
        return
    with key:
        try:
            start, _ = winreg.QueryValueEx(key, "LastUsedTimeStart")  # type: ignore[attr-defined]
            stop, _ = winreg.QueryValueEx(key, "LastUsedTimeStop")  # type: ignore[attr-defined]
            yield start, stop
        except FileNotFoundError:
            pass  # a group of programs, or one that never used it
        count = winreg.QueryInfoKey(key)[0]  # type: ignore[attr-defined]
        names = [winreg.EnumKey(key, i) for i in range(count)]  # type: ignore[attr-defined]
    for name in names:
        yield from _microphone_uses(path + "\\" + name)


def is_microphone_in_use() -> bool:
    """True while a program records from the microphone."""
    # FILETIME: 100 ns steps since 1601. A use that began before the computer
    # started was cut off (power loss) and never got its stop time.
    now = int((time.time() + 11_644_473_600) * 10_000_000)
    booted = now - _getTickCount64() * 10_000
    return any(stop == 0 and start > booted for start, stop in _microphone_uses())


MEDIA_PROBES: "Tuple[Probe, ...]" = (app_keeps_display_on, is_microphone_in_use)


if __name__ == "__main__":
    while True:
        time.sleep(1)
        print(seconds_since_last_input(), is_screen_locked())
