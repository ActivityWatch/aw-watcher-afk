aw-watcher-afk
==============

[![Build Status](https://github.com/ActivityWatch/aw-watcher-afk/workflows/Build/badge.svg)](https://github.com/ActivityWatch/aw-watcher-afk/actions)

Watches your keyboard and mouse activity to determine if you are AFK (away from keyboard) or not.
By default, a period of at least 3 minutes inactivity is flagged as AFK.

## How to install

To install the pre-built application, go to https://activitywatch.net/downloads/

To build your own packaged application, run `make package`

To install the latest git version directly from github without cloning, run
`pip install git+https://github.com/ActivityWatch/aw-watcher-afk.git`

To install from a cloned version, cd into the directory and run
`poetry install` to install inside an virtualenv. If you want to install it
system-wide it can be installed with `pip install .`, but that has the issue
that it might not get the exact version of the dependencies due to not reading
the poetry.lock file.

## Windows screen lock detection

On Windows, the watcher asks whether the session is locked. It also treats an
input desktop other than `Default` (normally `Winlogon`), or access denied when
reading it, as locked. The desktop alone would miss the lock screen with clock
and picture (`LockApp.exe`), which is a window on `Default`. This only reads the
state, without switching desktops or changing input handling. The existing AFK loop then reports AFK at
lock detection even if a controller or other device keeps resetting idle time.

A UAC prompt **on the secure desktop counts as locked/AFK** for its duration.
If secure-desktop prompting is disabled and UAC stays on `Default`, the prompt
alone does not trigger AFK. Other errors fall back to ordinary
idle-time detection; an empty desktop name does not assert a lock either.

To validate on Windows, run `python -u aw_watcher_afk/windows.py > lock-check.txt`
from a source checkout. Each second it writes idle seconds and the lock boolean.
Check that normal activity prints `False`, Win+L prints `True`, and unlocking
returns to `False`. Repeat **inside an RDP session**, locking/unlocking that
session rather than the client machine, and check a secure-desktop UAC prompt.
Also check the watcher's AFK timeline with idle below the timeout: lock should
start AFK at the next poll, input while locked must not clear AFK, and unlock
with fresh input should return to not-AFK. Stubbed API tests do not replace this
interactive console/RDP validation.

## Windows unexpected input diagnostic

For controller-related or unexplained Windows activity, see the
[read-only input diagnostic](docs/windows-input-diagnostic.md). It compares
Windows idle time with aggregate mouse/keyboard injection flags without
recording input content or changing AFK behavior.
