"""Linux: does an app ask the desktop to keep the screen on (video, calls)?

Video players, browsers and call apps "inhibit" the screensaver while they
play. GNOME, Cinnamon and MATE list these requests in the session manager, KDE
in PowerDevil. Both are asked through ``busctl``, and only for the kind of
request: who asks, and why, is not used. Playing sound asks to keep the computer
awake, not the screen. (The stated reason would not help: Firefox translates it.)
"""

import json
import shutil
import subprocess
from typing import Any, Optional

from .audio import host_env

# A hung bus must never stall the watcher's poll loop.
_QUERY_TIMEOUT = 2.0

# Inhibit flags of org.gnome.SessionManager: 8 is "session being marked idle".
_GNOME_IDLE = 8
# PowerDevil's PolicyAgent: 4 is ChangeScreenSettings (the screen stays on).
_KDE_SCREEN = 4
_KDE_UNUSED = 8  # no such policy

_GNOME = ("org.gnome.SessionManager", "/org/gnome/SessionManager")
_KDE = (
    "org.kde.Solid.PowerManagement.PolicyAgent",
    "/org/kde/Solid/PowerManagement/PolicyAgent",
)


class _NoSuchService(Exception):
    """The desktop asked for is not the one running."""


def _call(service: str, path: str, interface: str, method: str, *args: str) -> Any:
    """Call a method on the session bus and return its only result."""
    busctl = shutil.which("busctl")
    if busctl is None:
        raise _NoSuchService(service)
    result = subprocess.run(
        [busctl, "--user", "--json=short", "--auto-start=no", "call"]
        + [service, path, interface, method, *args],
        env=host_env(),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=_QUERY_TIMEOUT,
        check=False,
    )
    if result.returncode != 0:
        raise _NoSuchService(service)
    return json.loads(result.stdout)["data"][0]


def _gnome_keeps_screen_on() -> bool:
    for path in _call(*_GNOME, _GNOME[0], "GetInhibitors"):
        try:
            flags = _call(_GNOME[0], path, _GNOME[0] + ".Inhibitor", "GetFlags")
        except _NoSuchService:
            continue  # released since it was listed
        if flags & _GNOME_IDLE:
            return True
    return False


def _kde_keeps_screen_on() -> bool:
    def has_inhibition(policy: int) -> bool:
        return bool(_call(*_KDE, _KDE[0], "HasInhibition", "u", str(policy)))

    # For a session in the background (another user is in front) PowerDevil says
    # "yes" to any question, so ask for something that nobody can request too.
    return has_inhibition(_KDE_SCREEN) and not has_inhibition(_KDE_UNUSED)


def app_keeps_screen_on() -> Optional[bool]:
    """True while an app keeps the screen on.

    None if neither kind of desktop answers (e.g. a bare window manager).
    """
    for desktop in (_gnome_keeps_screen_on, _kde_keeps_screen_on):
        try:
            return desktop()
        except _NoSuchService:
            continue
    return None
