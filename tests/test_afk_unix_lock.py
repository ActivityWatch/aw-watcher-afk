import os
import subprocess
import unittest
from unittest.mock import patch

from aw_watcher_afk import unix


def completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


def session(locked, state="active", type="x11", remote="no"):
    """What loginctl prints for the properties below."""
    return completed(
        f"Type={type}\nRemote={remote}\nState={state}\nLockedHint={locked}\n"
    )


PROPERTIES = ["-p", "LockedHint", "-p", "State", "-p", "Type", "-p", "Remote"]
FAILED = completed(returncode=1, stderr="Failed to get path for session")
TIMEOUT = subprocess.TimeoutExpired("loginctl", 2)
# What loginctl prints for "auto" from outside any session (systemd 255).
NO_CALLER_SESSION = completed(
    returncode=1,
    stderr="Failed to get path for session 'auto': Caller does not belong to any "
    "known session and doesn't own any suitable session.",
)


def isolate_environment(test):
    """Restore os.environ after the test; drop the host's desktop meanwhile.

    The desktop that runs the tests must not add a second (busctl) query.
    """
    patcher = patch.dict(os.environ)
    patcher.start()
    test.addCleanup(patcher.stop)
    os.environ.pop("XDG_CURRENT_DESKTOP", None)


class UnixScreenLockTests(unittest.TestCase):
    def setUp(self):
        isolate_environment(self)
        self._reset()

    def tearDown(self):
        self._reset()

    @staticmethod
    def _reset():
        unix._loginctl_available = True
        unix._last_locked = False
        unix._failing_since = None
        unix._display_session = None
        unix._display_session_checked_at = None
        unix._in_background = False

    def _run_at(self, outcomes_by_time):
        """Call is_screen_locked() once per (time, outcome) pair, return results.

        No display session resolves, so a failure stays a single failed query.
        """
        results = []
        for now, outcome in outcomes_by_time:
            with patch.dict("os.environ", {"XDG_SESSION_ID": "c1"}, clear=False), patch(
                "aw_watcher_afk.unix.monotonic", return_value=now
            ), patch.object(unix, "_resolve_display_session", return_value=None), patch(
                "aw_watcher_afk.unix.subprocess.run", side_effect=[outcome]
            ):
                results.append(unix.is_screen_locked())
        return results

    def test_locked_hint_yes_is_locked(self):
        with patch("aw_watcher_afk.unix.subprocess.run", return_value=session("yes")):
            self.assertTrue(unix.is_screen_locked())

    def test_locked_hint_no_is_unlocked(self):
        with patch("aw_watcher_afk.unix.subprocess.run", return_value=session("no")):
            self.assertFalse(unix.is_screen_locked())

    def test_uses_xdg_session_id(self):
        with patch.dict("os.environ", {"XDG_SESSION_ID": "c2"}), patch(
            "aw_watcher_afk.unix.subprocess.run", return_value=session("no")
        ) as run:
            unix.is_screen_locked()
        self.assertEqual(
            run.call_args.args[0],
            ["loginctl", "show-session", "c2", *PROPERTIES],
        )

    def test_falls_back_to_auto_session(self):
        with patch.dict("os.environ", {}, clear=True), patch(
            "aw_watcher_afk.unix.subprocess.run", return_value=session("no")
        ) as run:
            unix.is_screen_locked()
        self.assertEqual(run.call_args.args[0][2], "auto")

    def test_resolves_display_session_when_auto_fails(self):
        # GNOME X11 may omit XDG_SESSION_ID and run outside the login cgroup so
        # "auto" fails; fall back to the user's Display session and cache it.
        answers = [
            NO_CALLER_SESSION,
            completed("c1\n"),
            session("yes"),
            session("no"),
        ]
        with patch.dict("os.environ", {}, clear=True), patch(
            # create=True: Windows has no os.getuid (CI 2026-12-25 windows-latest).
            "aw_watcher_afk.unix.os.getuid",
            return_value=1000,
            create=True,
        ), patch("aw_watcher_afk.unix.subprocess.run", side_effect=answers) as run:
            self.assertTrue(unix.is_screen_locked())
            self.assertFalse(unix.is_screen_locked())
        self.assertEqual(
            [c.args[0] for c in run.call_args_list],
            [
                ["loginctl", "show-session", "auto", *PROPERTIES],
                ["loginctl", "show-user", "1000", "-p", "Display", "--value"],
                ["loginctl", "show-session", "c1", *PROPERTIES],
                ["loginctl", "show-session", "c1", *PROPERTIES],
            ],
        )

    def test_cached_display_session_follows_a_new_login(self):
        # The watcher runs outside any session and cached c1. The user logs out
        # (c1 lingers with a frozen LockedHint=yes) and back in as c3. Every query
        # of c1 succeeds, so only the periodic re-read of Display notices (#88).
        unix._display_session = "c1"
        unix._display_session_checked_at = 0.0
        answers = [
            completed("c3\n"),
            session("no"),
        ]
        with patch.dict("os.environ", {}, clear=True), patch(
            "aw_watcher_afk.unix.os.getuid", return_value=1000, create=True
        ), patch("aw_watcher_afk.unix.monotonic", return_value=1000.0), patch(
            "aw_watcher_afk.unix.subprocess.run", side_effect=answers
        ) as run:
            self.assertFalse(unix.is_screen_locked())
        self.assertEqual(unix._display_session, "c3")
        self.assertEqual(
            [c.args[0] for c in run.call_args_list],
            [
                ["loginctl", "show-user", "1000", "-p", "Display", "--value"],
                ["loginctl", "show-session", "c3", *PROPERTIES],
            ],
        )

    def test_cached_display_session_is_not_reread_every_poll(self):
        unix._display_session = "c1"
        unix._display_session_checked_at = 990.0
        with patch.dict("os.environ", {}, clear=True), patch(
            "aw_watcher_afk.unix.monotonic", return_value=1000.0
        ), patch(
            "aw_watcher_afk.unix.subprocess.run", return_value=session("no")
        ) as run:
            unix.is_screen_locked()
        self.assertEqual(
            [c.args[0] for c in run.call_args_list],
            [["loginctl", "show-session", "c1", *PROPERTIES]],
        )

    def test_failed_display_reread_keeps_the_cached_session(self):
        unix._display_session = "c1"
        unix._display_session_checked_at = 0.0
        answers = [FAILED, session("yes")]
        with patch.dict("os.environ", {}, clear=True), patch(
            "aw_watcher_afk.unix.os.getuid", return_value=1000, create=True
        ), patch("aw_watcher_afk.unix.monotonic", return_value=1000.0), patch(
            "aw_watcher_afk.unix.subprocess.run", side_effect=answers
        ):
            self.assertTrue(unix.is_screen_locked())
        self.assertEqual(unix._display_session, "c1")

    def test_transient_auto_failure_does_not_switch_to_display_session(self):
        # Without XDG_SESSION_ID, a transient failure of "auto" (not "no
        # session") must not resolve and cache the Display session: every later
        # poll would ask that session instead of the caller's (review on #88).
        answers = [FAILED, session("no")]
        with patch.dict("os.environ", {}, clear=True), patch(
            "aw_watcher_afk.unix.os.getuid", return_value=1000, create=True
        ), patch("aw_watcher_afk.unix.subprocess.run", side_effect=answers) as run:
            self.assertFalse(unix.is_screen_locked())
            self.assertFalse(unix.is_screen_locked())
        self.assertIsNone(unix._display_session)
        self.assertEqual(
            [c.args[0] for c in run.call_args_list],
            [["loginctl", "show-session", "auto", *PROPERTIES]] * 2,
        )

    def test_resolve_display_session_when_getuid_is_missing(self):
        # windows-latest has no os.getuid. The suite still imports unix.py, so
        # this path must return None instead of AttributeError (CI 2026-12-25).
        class OsWithoutGetuid:
            pass

        with patch("aw_watcher_afk.unix.os", OsWithoutGetuid):
            self.assertIsNone(unix._resolve_display_session({}))

    def test_loginctl_error_with_no_prior_state_is_unlocked(self):
        # e.g. "Caller does not belong to any known session"
        with patch.dict("os.environ", {"XDG_SESSION_ID": "c1"}, clear=False), patch(
            "aw_watcher_afk.unix.subprocess.run", return_value=FAILED
        ):
            self.assertFalse(unix.is_screen_locked())
        self.assertTrue(unix._loginctl_available)

    def test_timeout_with_no_prior_state_is_unlocked(self):
        with patch("aw_watcher_afk.unix.subprocess.run", side_effect=TIMEOUT):
            self.assertFalse(unix.is_screen_locked())

    def test_failure_while_locked_keeps_locked(self):
        # Brief failures (error exit or timeout) must not read as an unlock.
        results = self._run_at(
            [
                (0, session("yes")),
                (5, FAILED),
                (10, TIMEOUT),
                (15, session("no")),
            ]
        )
        self.assertEqual(results, [True, True, True, False])

    def test_sustained_failure_while_locked_falls_back_to_unlocked(self):
        # A confirmed lock that can't be re-confirmed for the trust window must
        # not pin the watcher AFK after the user has unlocked.
        limit = unix._LOCK_STATE_TRUST_SECONDS
        with self.assertLogs("aw_watcher_afk.unix", level="WARNING") as cm:
            results = self._run_at(
                [
                    (0, session("yes")),
                    (10, FAILED),
                    (10 + limit - 1, FAILED),
                    (10 + limit, FAILED),
                    (10 + limit + 5, FAILED),
                ]
            )
        self.assertEqual(results, [True, True, True, False, False])
        self.assertEqual(len(cm.output), 1)
        self.assertIn("no longer trusting", cm.output[0])

    def test_success_after_sustained_failure_recovers(self):
        limit = unix._LOCK_STATE_TRUST_SECONDS
        with self.assertLogs("aw_watcher_afk.unix", level="WARNING"):
            results = self._run_at(
                [
                    (0, session("yes")),
                    (10, FAILED),
                    (10 + limit, FAILED),
                    (10 + limit + 5, session("yes")),
                ]
            )
        # Locked again once loginctl answers, and the failure streak is reset.
        self.assertEqual(results, [True, True, False, True])
        self.assertIsNone(unix._failing_since)

    def test_success_resets_failure_window(self):
        # Intermittent failures must not accumulate across successful queries.
        limit = unix._LOCK_STATE_TRUST_SECONDS
        results = self._run_at(
            [
                (0, session("yes")),
                (10, FAILED),
                (20, session("yes")),
                (30, FAILED),
                (30 + limit - 1, FAILED),
            ]
        )
        self.assertEqual(results, [True] * 5)

    def test_failures_after_unlock_stay_unlocked(self):
        # Failures never synthesise a lock either: an unlocked user is not
        # reported AFK, however long loginctl keeps failing.
        results = self._run_at(
            [(0, session("no"))] + [(t, FAILED) for t in (10, 400, 800)]
        )
        self.assertEqual(results, [False] * 4)

    def test_failures_while_unlocked_then_lock_is_detected(self):
        # Failures while unlocked must not poison the state: a later confirmed
        # lock is still detected, and is trusted through the follow-up failure.
        results = self._run_at(
            [
                (0, FAILED),
                (10, FAILED),
                (20, session("yes")),
                (25, FAILED),
            ]
        )
        self.assertEqual(results, [False, False, True, True])

    def test_missing_loginctl_disables_further_checks(self):
        with patch(
            "aw_watcher_afk.unix.subprocess.run", side_effect=FileNotFoundError
        ) as run:
            self.assertFalse(unix.is_screen_locked())
            self.assertFalse(unix.is_screen_locked())
        self.assertEqual(run.call_count, 1)

    def test_missing_loginctl_does_not_keep_a_stale_lock(self):
        unix._last_locked = True
        with patch("aw_watcher_afk.unix.subprocess.run", side_effect=FileNotFoundError):
            self.assertFalse(unix.is_screen_locked())
        # The handler must actually clear the stale lock, not merely return
        # False (the second call would return False either way).
        self.assertFalse(unix._last_locked)
        self.assertFalse(unix.is_screen_locked())


class UnixScreenLockPollingTests(unittest.TestCase):
    def setUp(self):
        isolate_environment(self)
        UnixScreenLockTests._reset()
        self.addCleanup(UnixScreenLockTests._reset)

    def test_a_short_lock_is_seen_on_the_next_poll(self):
        # afk.py polls every poll_time (5s). A lock shorter than the old 30s
        # query interval was answered from the cached "unlocked" and never
        # recorded (Greptile P1 on #88); every poll must ask logind.
        answers = [session("no"), session("yes"), session("no")]
        results = []
        with patch("aw_watcher_afk.unix.subprocess.run", side_effect=answers) as run:
            for now in [0.0, 5.0, 10.0]:
                with patch("aw_watcher_afk.unix.monotonic", return_value=now):
                    results.append(unix.is_screen_locked())
        self.assertEqual(results, [False, True, False])
        self.assertEqual(run.call_count, 3)

    def test_stale_xdg_session_id_falls_back_to_display_session(self):
        # A watcher started from a tmux server of an earlier login inherits
        # that login's XDG_SESSION_ID; logind no longer knows it. Resolve the
        # user's Display session for every poll while the ID stays unknown.
        answers = [
            completed(
                returncode=1,
                stderr="Failed to get path for session '7': No session '7' known",
            ),
            completed("c2\n"),
            session("yes"),
            completed(
                returncode=1,
                stderr="Failed to get path for session '7': No session '7' known",
            ),
            completed("c2\n"),
            session("no"),
        ]
        with patch.dict("os.environ", {"XDG_SESSION_ID": "7"}, clear=True), patch(
            "aw_watcher_afk.unix.os.getuid", return_value=1000, create=True
        ), patch("aw_watcher_afk.unix.subprocess.run", side_effect=answers) as run:
            self.assertTrue(unix.is_screen_locked())
            self.assertFalse(unix.is_screen_locked())
        self.assertEqual(
            [c.args[0] for c in run.call_args_list],
            [
                ["loginctl", "show-session", "7", *PROPERTIES],
                ["loginctl", "show-user", "1000", "-p", "Display", "--value"],
                ["loginctl", "show-session", "c2", *PROPERTIES],
                ["loginctl", "show-session", "7", *PROPERTIES],
                ["loginctl", "show-user", "1000", "-p", "Display", "--value"],
                ["loginctl", "show-session", "c2", *PROPERTIES],
            ],
        )

    def test_transient_failure_keeps_using_xdg_session_id(self):
        # Watcher in a second graphical session c5; the user's Display session
        # c2 is locked in the background. A failure that isn't "No session"
        # must not report c2's lock as c5's, not even for that one poll.
        answers = [FAILED, session("yes")]
        with patch.dict("os.environ", {"XDG_SESSION_ID": "c5"}, clear=True), patch(
            "aw_watcher_afk.unix.os.getuid", return_value=1000, create=True
        ), patch("aw_watcher_afk.unix.subprocess.run", side_effect=answers) as run:
            self.assertFalse(unix.is_screen_locked())
            self.assertTrue(unix.is_screen_locked())
        self.assertEqual(
            [c.args[0] for c in run.call_args_list],
            [["loginctl", "show-session", "c5", *PROPERTIES]] * 2,
        )

    def test_a_session_that_is_not_the_desktop_is_not_asked(self):
        # logind still knows the session in XDG_SESSION_ID, but the user is
        # somewhere else: a login that a tmux server keeps alive after logout,
        # with the hint frozen, or an ssh login.
        for left in [
            session("yes", state="closing"),
            session("no", state="closing"),
            session("no", type="tty", remote="yes"),
        ]:
            for hint in ["yes", "no"]:
                UnixScreenLockTests._reset()
                answers = [left, completed("c2\n"), session(hint)]
                with patch.dict("os.environ", {"XDG_SESSION_ID": "7"}), patch(
                    "aw_watcher_afk.unix.os.getuid", return_value=1000, create=True
                ), patch(
                    "aw_watcher_afk.unix.subprocess.run", side_effect=answers
                ) as run:
                    self.assertEqual(unix.is_screen_locked(), hint == "yes")
                self.assertEqual(run.call_args.args[0][2], "c2")

    def test_a_left_session_without_a_desktop_is_a_failed_query(self):
        # Its frozen "locked" must not hold the user AFK, and a failed lookup of
        # the desktop must not read as an unlock either.
        for before in [False, True]:
            UnixScreenLockTests._reset()
            unix._last_locked = before
            answers = [session("yes", state="closing"), FAILED]
            with patch.dict("os.environ", {"XDG_SESSION_ID": "7"}), patch(
                "aw_watcher_afk.unix.os.getuid", return_value=1000, create=True
            ), patch("aw_watcher_afk.unix.subprocess.run", side_effect=answers):
                self.assertEqual(unix.is_screen_locked(), before)
            self.assertIsNotNone(unix._failing_since)

    def test_a_frozen_lock_of_the_last_desktop_expires(self):
        # logind can keep naming a session as the user's desktop while it
        # lingers after the logout. Every query succeeds and says "locked".
        left = session("yes", state="closing")
        limit = unix._LOCK_STATE_TRUST_SECONDS
        for xdg_session_id in [{"XDG_SESSION_ID": "7"}, {}]:
            UnixScreenLockTests._reset()
            unix._last_locked = True
            unix._display_session = "7"
            results = []
            for now in [0.0, limit - 1, limit]:
                with patch.dict("os.environ", xdg_session_id, clear=True), patch(
                    "aw_watcher_afk.unix.monotonic", return_value=now
                ), patch.object(
                    unix, "_resolve_display_session", return_value="7"
                ), patch("aw_watcher_afk.unix.subprocess.run", return_value=left):
                    results.append(unix.is_screen_locked())
            self.assertEqual(results, [True, True, False])

    def test_a_background_or_remote_desktop_is_asked_itself(self):
        for own in [
            session("yes", state="online"),
            session("yes", type="x11", remote="yes"),
        ]:
            with patch.dict("os.environ", {"XDG_SESSION_ID": "c5"}), patch(
                "aw_watcher_afk.unix.subprocess.run", side_effect=[own]
            ):
                self.assertTrue(unix.is_screen_locked())


    def test_media_counts_only_while_this_session_is_in_front(self):
        with patch.object(
            unix, "app_keeps_screen_on", return_value=True
        ), patch.object(unix, "is_microphone_in_use", return_value=True):
            for state, expected in [
                ("active", [True, True]),
                # Another user or a text console is in front, without a lock.
                ("online", [False, False]),
                ("active", [True, True]),
            ]:
                with patch(
                    "aw_watcher_afk.unix.subprocess.run",
                    return_value=session("no", state=state),
                ):
                    self.assertFalse(unix.is_screen_locked())
                self.assertEqual([probe() for probe in unix.MEDIA_PROBES], expected)


class LockersWithoutHintTests(unittest.TestCase):
    def setUp(self):
        isolate_environment(self)
        UnixScreenLockTests._reset()
        self.addCleanup(UnixScreenLockTests._reset)

    def _ask(self, desktop, *answers):
        with patch.dict("os.environ", {"XDG_CURRENT_DESKTOP": desktop}), patch(
            "aw_watcher_afk.unix.subprocess.run", side_effect=answers
        ) as run:
            return unix.is_screen_locked(), run

    def test_cinnamon_xfce_and_mate_are_asked_themselves(self):
        for desktop, name, path in [
            ("X-Cinnamon", "org.cinnamon.ScreenSaver", "/org/cinnamon/ScreenSaver"),
            ("XFCE", "org.xfce.ScreenSaver", "/org/xfce/ScreenSaver"),
            ("MATE", "org.mate.ScreenSaver", "/org/mate/ScreenSaver"),
        ]:
            locked, run = self._ask(desktop, session("no"), completed("b true\n"))
            self.assertTrue(locked)
            command = run.call_args.args[0]
            self.assertEqual(command[0], "busctl")
            self.assertIn("--auto-start=no", command)
            self.assertEqual(command[-4:], [name, path, name, "GetActive"])
            locked, _ = self._ask(desktop, session("no"), completed("b false\n"))
            self.assertFalse(locked)

    def test_a_locker_that_does_not_answer_is_unlocked(self):
        for answers in [[FAILED, FAILED], [TIMEOUT], [FileNotFoundError("busctl")]]:
            locked, _ = self._ask("XFCE", session("no"), *answers)
            self.assertFalse(locked)
        self.assertTrue(unix._loginctl_available)

    def test_a_locker_timeout_while_locked_keeps_locked(self):
        # On Cinnamon and Xfce the locker is the only lock signal. A busctl
        # timeout while locked is a failed query, not a confirmed unlock: it
        # must not emit not-afk and split the locked interval (review on #88).
        results = []
        for now, locker in [(0.0, completed("b true\n")), (5.0, TIMEOUT)]:
            with patch("aw_watcher_afk.unix.monotonic", return_value=now):
                results.append(self._ask("X-Cinnamon", session("no"), locker)[0])
        self.assertEqual(results, [True, True])
        # The failure window still bounds it, as for loginctl.
        with patch(
            "aw_watcher_afk.unix.monotonic",
            return_value=5.0 + unix._LOCK_STATE_TRUST_SECONDS,
        ):
            self.assertFalse(self._ask("X-Cinnamon", session("no"), TIMEOUT)[0])

    def test_a_locker_error_while_locked_keeps_locked(self):
        # The bus can't be reached, or the locker runs but the call fails.
        for owned in [FAILED, TIMEOUT, completed("b true\n")]:
            unix._last_locked = True
            locked, _ = self._ask("MATE", session("no"), FAILED, owned)
            self.assertTrue(locked)

    def test_a_locker_that_is_not_running_is_unlocked(self):
        # Another locker did set the hint; after the unlock nobody owns the name.
        unix._last_locked = True
        locked, run = self._ask("XFCE", session("no"), FAILED, completed("b false\n"))
        self.assertFalse(locked)
        self.assertEqual(
            run.call_args.args[0][-3:], ["NameHasOwner", "s", "org.xfce.ScreenSaver"]
        )

    def test_the_hint_is_enough_and_other_desktops_are_not_asked(self):
        locked, run = self._ask("XFCE", session("yes"))
        self.assertTrue(locked)
        self.assertEqual(run.call_count, 1)
        locked, run = self._ask("ubuntu:GNOME", session("no"))
        self.assertFalse(locked)
        self.assertEqual(run.call_count, 1)


class SystemEnvTests(unittest.TestCase):
    def test_unpackaged_environment_is_left_alone(self):
        env = {"LD_LIBRARY_PATH": "/opt/lib", "PATH": "/bin"}
        with patch.dict("os.environ", env, clear=True), patch.object(
            unix.sys, "frozen", False, create=True
        ):
            self.assertEqual(unix._system_env(), env)

    def test_packaged_watcher_clears_nested_pyinstaller_library_path(self):
        # aw-qt (also a PyInstaller binary) passes its bundle dir as
        # LD_LIBRARY_PATH, which aw-watcher-afk saves as LD_LIBRARY_PATH_ORIG.
        # Restoring LD_LIBRARY_PATH_ORIG would still break system binaries.
        env = {
            "LD_LIBRARY_PATH": "/home/user/activitywatch/aw-watcher-afk",
            "LD_LIBRARY_PATH_ORIG": "/home/user/activitywatch",
            "PATH": "/bin",
        }
        with patch.dict("os.environ", env, clear=True), patch.object(
            unix.sys, "frozen", True, create=True
        ):
            self.assertEqual(unix._system_env(), {"PATH": "/bin"})

    def test_packaged_watcher_drops_a_library_path_it_set_itself(self):
        env = {"LD_LIBRARY_PATH": "/tmp/_MEI1", "PATH": "/bin"}
        with patch.dict("os.environ", env, clear=True), patch.object(
            unix.sys, "frozen", True, create=True
        ):
            self.assertEqual(unix._system_env(), {"PATH": "/bin"})

    def test_loginctl_gets_the_system_environment(self):
        UnixScreenLockTests._reset()
        self.addCleanup(UnixScreenLockTests._reset)
        with patch.object(unix, "_system_env", return_value={"X": "1"}), patch(
            "aw_watcher_afk.unix.subprocess.run", return_value=session("no")
        ) as run:
            unix.is_screen_locked()
        self.assertEqual(run.call_args.kwargs["env"], {"X": "1"})


if __name__ == "__main__":
    unittest.main()
