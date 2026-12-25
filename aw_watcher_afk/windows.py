import ctypes
import time
from ctypes import POINTER, Structure, c_ulonglong
from ctypes.wintypes import BOOL, DWORD, UINT
from typing import TYPE_CHECKING, Iterator, Tuple

if TYPE_CHECKING:  # so that this file still runs on its own
    from .media import Probe

ULONGLONG = c_ulonglong

# How far dwTime may lead the sampled tick and still count as fresh input.
# The observed lead is one ~15.6 ms timer tick; a minute leaves ample margin.
_MAX_INPUT_AHEAD_MS = 60_000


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
    # TODO: Windows implementation (e.g. WTSQuerySessionInformation)
    return False


def seconds_since_last_input() -> float:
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
        return 0.0

    return diff_ms / 1000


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
