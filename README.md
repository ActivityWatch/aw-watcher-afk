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

## Count video and calls as activity (opt-in)

Watching a video or sitting in a call without touching the keyboard or mouse
becomes AFK after the timeout. To count it as activity instead, start the
watcher with `--detect-media`, or set this in its config and restart it:

```toml
[aw-watcher-afk]
detect_media = true
```

After about 60 seconds without input the watcher asks, at most every 15 seconds:

| | A video is playing | A call is on |
|---|---|---|
| **Windows** | a program keeps the display on | a program uses the microphone |
| **macOS** | the app in front keeps the display on | a program uses the microphone (macOS 14.2 or later) |
| **Linux** | an app keeps the screen on (GNOME, Cinnamon, MATE, KDE) | a program records from a microphone (`pactl`) |

- Locking the screen always goes AFK (on Linux for desktops that report the lock
  to systemd-logind, such as GNOME and KDE, and for the lockers of Cinnamon,
  Xfce and MATE, which the watcher asks itself).
- On macOS and Linux, a session behind another user's (or, on Linux, behind a
  text console) doesn't count.
- Playing only sound, such as music, does not count.
- When the video or call ends, you become AFK from that moment, not from your
  last input. Events already stored are not changed.
- Only whether something was found is used. Which program it was, or anything
  it shows or says, is neither stored nor logged.
- If a check fails or isn't available, ordinary idle detection applies.

Known limits: programs that keep the display on or the microphone open all the
time (such as "caffeine" tools or some noise filters) make you count as present
until you lock the screen. On Windows and Linux the video may be behind another
window. On Linux, players that only ask the X server (such as mpv) are not seen,
and some Firefox versions (153, for one) also keep the screen on for sound in
the visible tab. In Firefox, a muted clip that plays by itself on an open page
(an ad, a preview) also counts, however small, if it has a sound track.
In Safari, a muted video and a video on repeat don't count, because Safari lets
the display sleep while they play.
