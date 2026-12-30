import logging
import os
import platform
from datetime import datetime, timedelta, timezone
from time import monotonic, sleep
from typing import Optional

from aw_client import ActivityWatchClient
from aw_core.models import Event

from .config import load_config
from .media import MediaPresence, any_probe

system = platform.system()

if system == "Windows":
    # noreorder
    from .windows import MEDIA_PROBES, seconds_since_last_input, is_screen_locked  # fmt: skip
elif system == "Darwin":
    # noreorder
    from .macos import MEDIA_PROBES, seconds_since_last_input, is_screen_locked  # fmt: skip
elif system == "Linux":
    # noreorder
    from .unix import MEDIA_PROBES, seconds_since_last_input, is_screen_locked  # fmt: skip
else:
    raise Exception(f"Unsupported platform: {system}")


logger = logging.getLogger(__name__)
td1ms = timedelta(milliseconds=1)


class Settings:
    def __init__(self, config_section, timeout=None, poll_time=None):
        # Time without input before we're considering the user as AFK
        self.timeout = timeout or config_section["timeout"]
        # How often we should poll for input activity
        self.poll_time = poll_time or config_section["poll_time"]

        assert self.timeout >= self.poll_time


class AFKWatcher:
    # Set when --detect-media is enabled.
    media: Optional[MediaPresence] = None

    def __init__(self, args, testing=False):
        # Read settings from config
        self.settings = Settings(
            load_config(testing), timeout=args.timeout, poll_time=args.poll_time
        )

        self.client = ActivityWatchClient(
            "aw-watcher-afk", host=args.host, port=args.port, testing=testing
        )
        self.bucketname = "{}_{}".format(
            self.client.client_name, self.client.client_hostname
        )

        if getattr(args, "detect_media", False):
            self.media = MediaPresence(any_probe(MEDIA_PROBES), self.settings.timeout)

        # Store initial parent PID for orphan detection
        self._initial_ppid = os.getppid()

    def ping(self, afk: bool, timestamp: datetime, duration: float = 0):
        data = {"status": "afk" if afk else "not-afk"}
        e = Event(timestamp=timestamp, duration=duration, data=data)
        pulsetime = self.settings.timeout + self.settings.poll_time
        self.client.heartbeat(self.bucketname, e, pulsetime=pulsetime, queued=True)

    def run(self):
        logger.info("aw-watcher-afk started")

        # Register before connecting: the queue creates the bucket and retries
        # delivery even if the server is still starting.
        eventtype = "afkstatus"
        self.client.create_bucket(self.bucketname, eventtype, queued=True)

        # Start afk checking loop
        with self.client:
            self.heartbeat_loop()

    def heartbeat_loop(self):
        afk = False
        # When the current AFK period started (set on each transition to AFK)
        afk_start: Optional[datetime] = None
        # When the current not-afk period started (set on each transition out
        # of AFK). After an unlock without HID input this is later than
        # last_input, which still predates the lock.
        not_afk_start: Optional[datetime] = None
        # Last time a video or call was observed.
        media_last_seen: Optional[float] = None
        media_previous_wall: Optional[datetime] = None
        media_previous_tick: Optional[float] = None
        media_sleep_seconds = 0.0
        while True:
            try:
                if system in ["Darwin", "Linux"] and os.getppid() != self._initial_ppid:
                    logger.info(
                        "afkwatcher stopped because parent process died "
                        f"(ppid changed from {self._initial_ppid} to {os.getppid()})"
                    )
                    break

                now = datetime.now(timezone.utc)
                # Read both clocks together: the checks below can take seconds.
                media_tick = monotonic()
                try:
                    seconds_since_input = seconds_since_last_input()
                except OSError:
                    if system != "Windows":
                        raise
                    logger.exception(
                        "seconds_since_last_input() failed; "
                        "retrying without changing AFK state"
                    )
                    sleep(self.settings.poll_time)
                    continue
                locked = is_screen_locked()
                if self.media is not None:
                    resumed_after_gap = False
                    if media_previous_wall is not None and media_previous_tick is not None:
                        # On macOS and Linux monotonic time stops during sleep. Age retained
                        # observations by the missing time and invalidate the cache.
                        # Large forward wall-clock corrections use the same safe
                        # fallback; rollback never makes an observation younger.
                        elapsed = (now - media_previous_wall).total_seconds()
                        missing = elapsed - (media_tick - media_previous_tick)
                        if missing > self.settings.poll_time:
                            media_sleep_seconds += missing
                            resumed_after_gap = True
                            self.media.reset()
                        elif elapsed > self.settings.timeout + self.settings.poll_time:
                            # On Windows it runs on during sleep, so the age is
                            # already right.
                            resumed_after_gap = True
                            self.media.reset()
                    media_previous_wall, media_previous_tick = now, media_tick
                    media_now = media_tick + media_sleep_seconds
                    # Process pre-sleep inactivity before accepting wake-time
                    # media: an assertion that survives sleep must not erase the
                    # gap. The next poll can resume presence from a fresh probe.
                    if not locked and not resumed_after_gap:
                        seen_ago = self.media.seconds_since_seen(seconds_since_input)
                        if seen_ago is not None:
                            observed = media_now - seen_ago
                            media_last_seen = max(media_last_seen or observed, observed)
                    if media_last_seen is not None:
                        # Media counts as activity at the moment it was last
                        # observed, so AFK later starts there rather than being
                        # backdated over the media interval. This also runs on
                        # the poll that detects a lock, so the lock-triggered
                        # AFK starts at the lock, not at the last real input.
                        seconds_since_input = min(
                            seconds_since_input,
                            media_now - media_last_seen,
                        )
                    if locked:
                        # Lock always wins, and media seen before the lock must
                        # not backdate presence into the locked interval.
                        self.media.reset()
                        media_last_seen = None
                last_input = now - timedelta(seconds=seconds_since_input)
                # An event starting before the not-afk event it follows cannot
                # merge into it and is stored separately (see aw-watcher-afk#61).
                # After an unlock without HID input, last_input still predates
                # the not-afk period, so anchor on that period's start instead.
                # The not-afk event itself starts at not_afk_start + 1ms, so
                # clamp to that: the closing ping when becoming AFK again would
                # otherwise land 1ms early and be stored as a duplicate.
                if not_afk_start is not None and last_input < not_afk_start + td1ms:
                    last_input = not_afk_start + td1ms
                logger.debug(f"Seconds since last input: {seconds_since_input}")
                logger.debug(f"Screen locked: {locked}")

                # Screen lock means the user is away even if HID idle time is
                # low (e.g. mouse jiggle, background audio). While locked we
                # must not transition back to not-afk based on synthetic input.
                # If no longer AFK
                if afk and not locked and seconds_since_input < self.settings.timeout:
                    logger.info("No longer AFK")
                    # If the last input predates the AFK period (unlock without
                    # HID input, e.g. face/fingerprint unlock), end it at unlock
                    # detection: events starting before the AFK event would be
                    # stored out of order (see aw-watcher-afk#61).
                    afk_end = (
                        now
                        if afk_start is not None and last_input <= afk_start
                        else last_input
                    )
                    afk_start = None
                    not_afk_start = afk_end
                    self.ping(afk, timestamp=afk_end)
                    afk = False
                    # ping with timestamp+1ms with the next event (to ensure the latest event gets retrieved by get_event)
                    self.ping(afk, timestamp=afk_end + td1ms)
                # If becomes AFK
                elif not afk and (
                    seconds_since_input >= self.settings.timeout or locked
                ):
                    logger.info("Became AFK" + (" (screen locked)" if locked else ""))
                    # When the lock is the trigger and HID idle is still below
                    # the timeout, AFK starts at lock detection, not last_input,
                    # so pre-lock (unlocked) idle time isn't counted as AFK.
                    lock_triggered = (
                        locked and seconds_since_input < self.settings.timeout
                    )
                    afk_start = now if lock_triggered else last_input
                    not_afk_start = None
                    afk_duration = (
                        0.0 if lock_triggered else (now - afk_start).total_seconds()
                    )
                    self.ping(afk, timestamp=afk_start)
                    afk = True
                    # ping with timestamp+1ms with the next event (to ensure the latest event gets retrieved by get_event)
                    self.ping(afk, timestamp=afk_start + td1ms, duration=afk_duration)
                # Send a heartbeat if no state change was made
                else:
                    if afk:
                        # we need the +1ms here too, to make sure we don't "miss" the last heartbeat
                        # (if last_input hasn't changed)
                        # Anchor on the AFK start, not last_input: after a
                        # lock-triggered transition last_input predates the
                        # lock, and an earlier-starting heartbeat wouldn't
                        # merge into the AFK event but be stored separately.
                        start = afk_start or last_input
                        self.ping(
                            afk,
                            timestamp=start + td1ms,
                            duration=(now - start).total_seconds(),
                        )
                    else:
                        # last_input is already clamped to not_afk_start + 1ms
                        # above, so this heartbeat can't predate the not-afk
                        # event it extends (see aw-watcher-afk#61).
                        self.ping(afk, timestamp=last_input)

                sleep(self.settings.poll_time)

            except KeyboardInterrupt:
                logger.info("aw-watcher-afk stopped by keyboard interrupt")
                break
