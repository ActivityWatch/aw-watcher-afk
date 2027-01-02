import logging
import os
import subprocess
import sys
import time
from time import monotonic, sleep
from typing import Dict, Optional, Tuple

from .audio import is_microphone_in_use
from .inhibitors import app_keeps_screen_on
from .listeners import GamepadListener, KeyboardListener, MouseListener
from .media import Probe

# Idle time is elapsed time, so measure it on a clock that DST changes, NTP
# steps and manual clock changes can't move. On Linux, CLOCK_BOOTTIME also
# keeps counting during suspend, so a resume without input still reports the
# time away.
#
# This module is the Linux implementation: afk.py imports it only when
# platform.system() == "Linux" (Darwin uses macos.py, Windows uses windows.py).
# The monotonic fallback exists so the module can still be imported by tests on
# other platforms (CLOCK_BOOTTIME is Linux-only); it is not a macOS/BSD code
# path in production.
if sys.platform.startswith("linux"):

    def _elapsed() -> float:
        return time.clock_gettime(time.CLOCK_BOOTTIME)

else:

    def _elapsed() -> float:
        return time.monotonic()


class LastInputUnix:
    def __init__(self):
        self.logger = logging.getLogger(__name__)
        # self.logger.setLevel(logging.DEBUG)

        self._start_listeners()
        self.last_activity = _elapsed()

    def _start_listeners(self):
        self._start_mouse_listener()
        self._start_keyboard_listener()
        self._start_gamepad_listener()

    def _start_mouse_listener(self):
        self.mouseListener = MouseListener()
        self.mouseListener.start()

    def _start_keyboard_listener(self):
        self.keyboardListener = KeyboardListener()
        self.keyboardListener.start()

    def _start_gamepad_listener(self):
        # Optional: gamepad support via evdev (Linux only).
        # Starts silently if evdev is not installed or no gamepads are found.
        self.gamepadListener = GamepadListener()
        self.gamepadListener.start()

    def _check_listeners(self):
        """Check if input listeners are still alive, restart if dead.

        Pynput listeners can silently die when the X server restarts
        (e.g. after suspend/resume, display server crash, or session switch).
        Without this check, the watcher would permanently report AFK.

        See: https://github.com/ActivityWatch/aw-watcher-afk/issues/27
        """
        # Only restart the gamepad listener if it was actually running before
        # and all its threads died (e.g. device unplugged). Without this guard,
        # systems without a gamepad would trigger a restart on every poll,
        # since is_alive() is always False when start() returned early.
        mouse_died = not self.mouseListener.is_alive()
        keyboard_died = not self.keyboardListener.is_alive()
        gamepad_died = self.gamepadListener.needs_restart()
        if not (mouse_died or keyboard_died or gamepad_died):
            return

        if gamepad_died and (mouse_died or keyboard_died):
            self.logger.warning(
                "All input listeners died (X server restart?), reinitializing..."
            )
        elif gamepad_died:
            self.logger.warning(
                "Gamepad listener died (device removed?), reinitializing..."
            )
        else:
            self.logger.warning(
                "Input listeners died (X server restart?), reinitializing..."
            )
        # When recovering the keyboard or mouse listener (e.g. after an X
        # server restart), also rescan for gamepads if none is being read: a
        # controller connected since the last scan would otherwise stay
        # invisible, because needs_restart() is False when no gamepad was found.
        rescan_gamepad = gamepad_died or (
            (mouse_died or keyboard_died) and not self.gamepadListener.is_alive()
        )
        # Restart only the listeners that actually died. Stopping a healthy
        # pynput listener discards events it has already buffered, and stopping
        # a healthy keyboard listener also drops its held-key state, so
        # restarting everything because a gamepad disconnected could lose input
        # that has not been polled yet.
        replaced = []
        if mouse_died:
            replaced.append(self.mouseListener)
        if keyboard_died:
            replaced.append(self.keyboardListener)
        if rescan_gamepad:
            replaced.append(self.gamepadListener)
        # Only a listener that is still running needs stop(), as on master; a
        # dead one is just replaced.
        for listener in replaced:
            if listener.is_alive():
                listener.stop()
        # A replaced listener may still hold input recorded before it stopped
        # (e.g. a button pressed just before the controller disconnected, or on
        # a second controller whose reader was still running). stop() leaves
        # the event flag intact, so read it after stopping, when no more input
        # can arrive, and before the poll moves on to the new listeners.
        had_pending_input = any(listener.has_new_event() for listener in replaced)
        if mouse_died:
            self._start_mouse_listener()
        if keyboard_died:
            self._start_keyboard_listener()
        if rescan_gamepad:
            self._start_gamepad_listener()
        # A dead keyboard or mouse listener couldn't record input, so its
        # stale last_activity would report a false AFK gap: reset it. A
        # gamepad dying (e.g. a controller powering off while the user is
        # away) says nothing about keyboard/mouse input, so keep the idle
        # time rather than marking an away user as active.
        if mouse_died or keyboard_died or had_pending_input:
            self.last_activity = _elapsed()

    def seconds_since_last_input(self) -> float:
        # TODO: This has a delay of however often it is called.
        #       Could be solved by creating a custom listener.
        self._check_listeners()
        now = _elapsed()
        has_event = (
            self.mouseListener.has_new_event()
            or self.keyboardListener.has_new_event()
            or self.gamepadListener.has_new_event()
        )
        if has_event:
            self.logger.debug("New event")
            self.last_activity = now
            # Get/clear events
            self.mouseListener.next_event()
            self.keyboardListener.next_event()
            self.gamepadListener.next_event()
        return now - self.last_activity


_last_input_unix = None


def seconds_since_last_input():
    global _last_input_unix

    if _last_input_unix is None:
        _last_input_unix = LastInputUnix()

    return _last_input_unix.seconds_since_last_input()


logger = logging.getLogger(__name__)

# Set to False once we know loginctl isn't installed (non-systemd systems),
# so we stop spawning a process on every poll.
_loginctl_available = True
# Last state loginctl confirmed. A failed query returns this instead of
# False, so a brief failure while locked doesn't read as an unlock.
_last_locked = False
# When the current streak of failed queries began (time.monotonic()), or None
# if the last query succeeded.
_failing_since: Optional[float] = None
# How long the last confirmed lock state is trusted while queries keep failing.
# Long enough to ride out a logind restart or a slow bus, short enough that a
# lock that can no longer be re-confirmed can't pin the watcher AFK forever
# after the user has unlocked and resumed activity.
_LOCK_STATE_TRUST_SECONDS = 300.0
# Cached display session ID resolved via ``loginctl show-user`` when the
# session from $XDG_SESSION_ID or ``auto`` can't be queried.
_display_session: Optional[str] = None
# The cached Display session is re-read from logind this often. It stands in for
# "auto" outside any session, so nothing else notices when the user logs out and
# back in: the old session can linger (KillUserProcesses=no) with a frozen
# LockedHint while the user's Display is now a new one.
_DISPLAY_SESSION_REVALIDATE_SECONDS = 60.0
_display_session_checked_at: Optional[float] = None
# Whether the last answer said that another session is in front of this one.
_in_background = False


# What logind says when there is no session to ask, as opposed to a transient
# failure: a session ID it doesn't know, and "auto" from outside any session.
_NO_SESSION = ("No session", "does not belong to any known session")

# Desktops whose locker never sets LockedHint, and the name it answers to on the
# session bus. The key is what the desktop puts into $XDG_CURRENT_DESKTOP.
_LOCKERS_WITHOUT_HINT = {
    "X-CINNAMON": "org.cinnamon.ScreenSaver",
    "XFCE": "org.xfce.ScreenSaver",
    "MATE": "org.mate.ScreenSaver",
}


def _system_env() -> Dict[str, str]:
    """The environment for a system program, without PyInstaller's libraries.

    The packaged watcher runs with LD_LIBRARY_PATH pointing at its bundled
    libraries, which a system binary such as loginctl or busctl may fail to
    load with. When aw-qt (also a PyInstaller binary) spawns aw-watcher-afk,
    aw-qt's bundle directory is inherited as LD_LIBRARY_PATH_ORIG, so restoring
    LD_LIBRARY_PATH_ORIG still breaks system binaries. Clear both when frozen.
    """
    env = dict(os.environ)
    if getattr(sys, "frozen", False):
        env.pop("LD_LIBRARY_PATH", None)
        env.pop("LD_LIBRARY_PATH_ORIG", None)
    return env


def _resolve_display_session(env: Dict[str, str]) -> Optional[str]:
    """Ask logind for the current user's primary graphical session ID.

    Used when the session from $XDG_SESSION_ID or ``auto`` can't be queried
    (e.g. GNOME X11 sessions where aw-watcher-afk runs outside the login
    session cgroup, or a stale $XDG_SESSION_ID from an earlier login).
    """
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        # Windows has no os.getuid; this module is still imported by the test suite.
        return None
    try:
        result = subprocess.run(
            ["loginctl", "show-user", str(getuid()), "-p", "Display", "--value"],
            capture_output=True,
            text=True,
            timeout=2,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.debug(f"Failed to resolve display session: {e}")
        return None
    if result.returncode != 0:
        logger.debug(f"loginctl show-user failed: {result.stderr.strip()}")
        return None
    session = result.stdout.strip()
    return session or None


def _show_session(
    session: str, env: Dict[str, str]
) -> "subprocess.CompletedProcess[str]":
    """Ask logind for the lock state of a session, and what kind it is."""
    command = ["loginctl", "show-session", session]
    for name in ("LockedHint", "State", "Type", "Remote"):
        command += ["-p", name]
    return subprocess.run(command, capture_output=True, text=True, timeout=2, env=env)


def _properties(output: str) -> Dict[str, str]:
    """Parse the ``Name=value`` lines of loginctl."""
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def _is_not_the_desktop(properties: Dict[str, str]) -> bool:
    """Whether logind knows the session, but the user isn't at a desktop in it.

    A tmux server keeps the session it was started in alive after logout
    ("closing"), with whatever LockedHint it had. An ssh login never has one.
    """
    return properties.get("State") == "closing" or (
        properties.get("Remote") == "yes" and properties.get("Type") == "tty"
    )


def _after_failed_query() -> bool:
    """Return the screen-lock state to report after a failed loginctl query.

    A short failure streak keeps the last confirmed state, so a blip while
    locked doesn't emit a false ``not-afk`` transition and split the locked AFK
    interval. Once the streak has lasted ``_LOCK_STATE_TRUST_SECONDS`` the
    confirmed lock can no longer be trusted: we log one warning and fall back to
    unlocked, so real activity can bring the watcher back from AFK. Recovery is
    automatic on the first successful query.
    """
    global _last_locked, _failing_since

    now = monotonic()
    if _failing_since is None:
        _failing_since = now
    if _last_locked and now - _failing_since >= _LOCK_STATE_TRUST_SECONDS:
        logger.warning(
            "loginctl has been failing for %.0fs; no longer trusting the last "
            "confirmed locked state",
            now - _failing_since,
        )
        _last_locked = False
    return _last_locked


def is_screen_locked() -> bool:
    """Return True if the logind session reports the screen as locked.

    Queried on every poll. One loginctl call costs about 5 ms wall and 3.5 ms
    CPU, so at the default 5 s poll that is under 0.1% of a core; caching the
    answer would let short locks go unrecorded and start AFK late.
    """
    return _query_screen_locked()


def _query_screen_locked() -> bool:
    """Ask logind whether the session's screen is locked.

    Reads the session's ``LockedHint`` property, which desktop environments
    and lockers set via logind when the screen locks (GNOME, KDE Plasma, and
    others). Cinnamon's, Xfce's and MATE's lockers don't, so there the locker
    itself is asked too. Others that don't set it (e.g. plain i3lock) are not detected.

    Uses ``$XDG_SESSION_ID`` if set, else logind's ``auto`` session (the
    caller's session, or the user's display session). If that session can't be
    queried (e.g. a stale ``$XDG_SESSION_ID`` inherited from a tmux server of an
    earlier login), or isn't the user's desktop (that login lingering, or ssh),
    the user's display session is resolved and used instead. If a query fails, the
    last confirmed state is returned (False if there is none yet) for up to
    ``_LOCK_STATE_TRUST_SECONDS``, after which it falls back to unlocked. The
    check recovers on the first successful query.
    """
    global _loginctl_available, _last_locked, _failing_since, _display_session
    global _display_session_checked_at, _in_background

    if not _loginctl_available:
        return False

    env = _system_env()
    # The cached Display session only stands in for "auto": $XDG_SESSION_ID is
    # always tried first, and replaced only when logind doesn't know it.
    explicit_session = os.environ.get("XDG_SESSION_ID")
    if (
        not explicit_session
        and _display_session
        and monotonic() - (_display_session_checked_at or 0.0)
        >= _DISPLAY_SESSION_REVALIDATE_SECONDS
    ):
        # A failed read keeps the cached session; only a different answer replaces it.
        _display_session = _resolve_display_session(env) or _display_session
        _display_session_checked_at = monotonic()
    session = explicit_session or _display_session or "auto"
    try:
        result = _show_session(session, env)
    except FileNotFoundError:
        logger.info("loginctl not found, screen lock detection disabled")
        _loginctl_available = False
        _last_locked = False
        _in_background = False
        return False
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.debug(f"Failed to query screen lock state: {e}")
        return _after_failed_query()

    # Borrow the Display session only when logind says there is no session to
    # ask: a stale $XDG_SESSION_ID (e.g. inherited from a tmux server of an
    # earlier login) fails with "No session 'ID' known", and "auto" outside any
    # session with "Caller does not belong to any known session". The same goes
    # for a session the user has left, or an ssh login. Any other
    # failure is transient and must not borrow (and, for "auto", cache) another
    # session's LockedHint (a watcher in session c5 would go AFK while c2 is
    # locked).
    if (
        _is_not_the_desktop(_properties(result.stdout))
        if result.returncode == 0
        else any(m in result.stderr for m in _NO_SESSION)
    ):
        _display_session = _resolve_display_session(env)
        _display_session_checked_at = monotonic()
        if not _display_session:
            return _after_failed_query()
        if _display_session != session:
            try:
                result = _show_session(_display_session, env)
            except (OSError, subprocess.TimeoutExpired) as e:
                logger.debug(f"Failed to query display session {_display_session}: {e}")
                return _after_failed_query()

    if result.returncode != 0:
        logger.debug(f"loginctl failed: {result.stderr.strip()}")
        return _after_failed_query()
    properties = _properties(result.stdout)
    if properties.get("State") == "closing":
        # The user has left, and logind names no other session as the desktop.
        # The hint is frozen, so it confirms nothing.
        return _after_failed_query()
    _in_background = properties.get("State") == "online"
    locked = properties.get("LockedHint") == "yes" or _locker_is_active()
    if locked is None:
        # The locker is the only lock signal on these desktops; a failed
        # question to it is a failed query, not a confirmed unlock.
        return _after_failed_query()
    _failing_since = None
    _last_locked = locked
    return _last_locked


def _busctl_call(*args: str) -> "subprocess.CompletedProcess[str]":
    """Call a method on the session bus. busctl comes with systemd, like loginctl."""
    return subprocess.run(
        ["busctl", "--user", "--auto-start=no", "call", *args],
        capture_output=True,
        text=True,
        timeout=2,
        env=_system_env(),
    )


def _locker_is_active() -> Optional[bool]:
    """Ask the desktop's own locker, where it is known not to set LockedHint.

    A locker that isn't running (or another one in its place) counts as
    unlocked: it must not hold the user AFK. Returns None if the question
    failed in any other way, so the caller keeps the last confirmed state.
    """
    desktops = os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":")
    name = next(
        (_LOCKERS_WITHOUT_HINT[d] for d in desktops if d in _LOCKERS_WITHOUT_HINT), None
    )
    if name is None:
        return False
    bus = "org.freedesktop.DBus"
    try:
        result = _busctl_call(name, "/" + name.replace(".", "/"), name, "GetActive")
        if result.returncode == 0:
            return result.stdout.strip() == "b true"
        # Is it just not running? The error text depends on the bus daemon.
        owned = _busctl_call(
            bus, "/org/freedesktop/DBus", bus, "NameHasOwner", "s", name
        )
    except FileNotFoundError:
        return False
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.debug(f"Failed to ask {name}: {e}")
        return None
    if owned.returncode == 0 and owned.stdout.strip() == "b false":
        return False
    logger.debug(f"Failed to ask {name}: {result.stderr.strip()}")
    return None


def is_video_playing() -> Optional[bool]:
    # Switching to another user or to a text console doesn't always lock, and
    # a video left playing there has nobody in front of it. The state comes from
    # is_screen_locked(), which the watcher asks first on every poll.
    return False if _in_background else app_keeps_screen_on()


def is_call_on() -> Optional[bool]:
    return False if _in_background else is_microphone_in_use()


MEDIA_PROBES: Tuple[Probe, ...] = (is_video_playing, is_call_on)


if __name__ == "__main__":
    while True:
        sleep(1)
        print(seconds_since_last_input(), is_screen_locked())
