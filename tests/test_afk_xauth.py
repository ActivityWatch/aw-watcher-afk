"""Xauthority compatibility for pynput's X connection (Mutter/Xwayland records).

The matcher tests run against the pinned python-xlib. The startup tests start a
real Xvfb with cookie authentication and import the listeners in a fresh
process, so no pre-installed patch can hide a missing install() call.
"""

import os
import secrets
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from Xlib import error
    from Xlib import xauth as xlib_xauth

    from aw_watcher_afk import xauth
except ImportError:  # python-xlib is a Linux-only dependency
    xauth = None  # type: ignore[assignment]

MIT = b"MIT-MAGIC-COOKIE-1"
XDM = b"XDM-AUTHORIZATION-1"
HOST = b"workstation"
STALE_HOST = b"old-hostname"
COOKIE = b"\x01\x02cookie-bytes-not-for-logs"
OTHER = b"\x09\x09other-cookie-bytes"
LOCAL = 256
WILD = 0xFFFF


def record(family, address, number, cookie, name=MIT):
    data = struct.pack(">H", family)
    for field in (address, number, name, cookie):
        data += struct.pack(">H", len(field)) + field
    return data


@unittest.skipIf(xauth is None, "requires python-xlib")
class CompatXauthorityTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)

    def lookup(self, *records, family=LOCAL, address=HOST, dispno=0, types=(MIT,)):
        path = Path(self._dir.name) / "Xauthority"
        path.write_bytes(b"".join(records))
        auth = xauth.CompatXauthority(str(path))
        return auth.get_best_auth(family, address, dispno, types)

    def assertRejected(self, *records, **kwargs):
        with self.assertRaises(error.XNoAuthError):
            self.lookup(*records, **kwargs)

    def test_exact_match(self):
        self.assertEqual(self.lookup(record(LOCAL, HOST, b"0", COOKIE)), (MIT, COOKIE))

    def test_exact_match_beats_fallbacks(self):
        self.assertEqual(
            self.lookup(
                record(LOCAL, HOST, b"", OTHER),
                record(WILD, HOST, b"0", OTHER),
                record(LOCAL, HOST, b"0", COOKIE),
            ),
            (MIT, COOKIE),
        )

    def test_exact_record_of_other_protocol_beats_wildcard(self):
        self.assertEqual(
            self.lookup(
                record(WILD, HOST, b"", OTHER),
                record(LOCAL, HOST, b"0", COOKIE, name=XDM),
                types=(MIT, XDM),
            ),
            (XDM, COOKIE),
        )

    def test_local_empty_number_with_current_host(self):
        self.assertEqual(self.lookup(record(LOCAL, HOST, b"", COOKIE)), (MIT, COOKIE))

    def test_local_empty_number_with_other_host_is_rejected(self):
        self.assertRejected(record(LOCAL, STALE_HOST, b"", COOKIE))

    def test_wildcard_with_display_number(self):
        self.assertEqual(
            self.lookup(record(WILD, STALE_HOST, b"0", COOKIE)), (MIT, COOKIE)
        )

    def test_wildcard_with_empty_number(self):
        self.assertEqual(
            self.lookup(record(WILD, STALE_HOST, b"", COOKIE)), (MIT, COOKIE)
        )

    def test_wildcard_explicit_number_beats_empty_number(self):
        self.assertEqual(
            self.lookup(
                record(WILD, STALE_HOST, b"0", COOKIE),
                record(WILD, STALE_HOST, b"", OTHER),
            ),
            (MIT, COOKIE),
        )

    def test_mutter_pair_with_stale_hostname(self):
        self.assertEqual(
            self.lookup(
                record(LOCAL, STALE_HOST, b"", COOKIE),
                record(WILD, STALE_HOST, b"", COOKIE),
            ),
            (MIT, COOKIE),
        )

    def test_other_display_number_is_rejected(self):
        self.assertRejected(
            record(WILD, HOST, b"1", COOKIE), record(LOCAL, HOST, b"1", COOKIE)
        )

    def test_unsupported_protocol_is_rejected(self):
        self.assertRejected(record(WILD, HOST, b"", COOKIE, name=b"OTHER-AUTH"))

    def connect_auth(self, *records, protocol="unix", dno=0):
        """Run python-xlib's real connection auth lookup after install()."""
        from Xlib.support import unix_connect

        original = xlib_xauth.Xauthority
        self.addCleanup(setattr, xlib_xauth, "Xauthority", original)
        xauth.install()
        path = Path(self._dir.name) / "Xauthority"
        path.write_bytes(b"".join(records))
        sock = mock.Mock()
        sock.getpeername.return_value = ("127.0.0.1", 6000 + dno)
        with mock.patch.dict(os.environ, {"XAUTHORITY": str(path)}):
            return unix_connect.new_get_auth(sock, "", protocol, "", dno)

    def test_install_reaches_xlib_connection_lookup(self):
        # Fails if python-xlib binds the class at import instead of call time.
        host = socket.gethostname().encode()
        self.assertEqual(
            self.connect_auth(record(WILD, STALE_HOST, b"", COOKIE)), (MIT, COOKIE)
        )
        self.assertEqual(
            self.connect_auth(record(LOCAL, host, b"", COOKIE)), (MIT, COOKIE)
        )

    def test_localhost_display_prefers_exact_local_record_over_wildcard(self):
        # DISPLAY=localhost:10 (ssh forwarding): python-xlib retries a loopback
        # miss as FamilyLocal + hostname. The wildcard must not pre-empt it.
        host = socket.gethostname().encode()
        self.assertEqual(
            self.connect_auth(
                record(LOCAL, host, b"10", COOKIE),
                record(WILD, STALE_HOST, b"", OTHER),
                protocol="tcp",
                dno=10,
            ),
            (MIT, COOKIE),
        )

    def test_localhost_display_still_falls_back_to_wildcard(self):
        self.assertEqual(
            self.connect_auth(
                record(WILD, STALE_HOST, b"", COOKIE), protocol="tcp", dno=10
            ),
            (MIT, COOKIE),
        )


@unittest.skipUnless(
    sys.platform.startswith("linux") and shutil.which("Xvfb") and xauth is not None,
    "requires Linux, python-xlib and Xvfb",
)
class ListenerStartupTest(unittest.TestCase):
    """Start the real listeners against an Xvfb that requires a cookie."""

    @classmethod
    def setUpClass(cls):
        cls._dir = tempfile.TemporaryDirectory()
        cls.cookie = secrets.token_bytes(16)
        cls.host = socket.gethostname().encode()
        authority = Path(cls._dir.name) / "server.auth"
        authority.write_bytes(record(LOCAL, cls.host, b"", cls.cookie))
        authority.chmod(0o600)
        read_fd, write_fd = os.pipe()
        try:
            cls.server = subprocess.Popen(
                [
                    "Xvfb",
                    "-displayfd",
                    str(write_fd),
                    "-auth",
                    str(authority),
                    "-screen",
                    "0",
                    "320x240x24",
                    "-nolisten",
                    "tcp",
                ],
                pass_fds=(write_fd,),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        finally:
            os.close(write_fd)
        with os.fdopen(read_fd) as pipe:
            if not select.select([pipe], [], [], 10)[0]:
                cls.server.kill()
                raise RuntimeError("Xvfb startup timed out")
            cls.number = pipe.readline().strip()
        if not cls.number:
            raise RuntimeError("Xvfb failed to allocate a display")

    @classmethod
    def tearDownClass(cls):
        cls.server.terminate()
        cls.server.wait(timeout=10)
        cls._dir.cleanup()

    def start_listeners(self, *records):
        authority = Path(self._dir.name) / "client.auth"
        authority.write_bytes(b"".join(records))
        authority.chmod(0o600)
        return subprocess.run(
            [
                sys.executable,
                "-c",
                """
import time
from aw_watcher_afk.listeners import KeyboardListener, MouseListener
listeners = [MouseListener(), KeyboardListener()]
for listener in listeners:
    listener.start()
time.sleep(0.5)
assert all(listener.is_alive() for listener in listeners)
for listener in listeners:
    listener.stop()
""",
            ],
            env=dict(os.environ, DISPLAY=":" + self.number, XAUTHORITY=str(authority)),
            capture_output=True,
            timeout=30,
        )

    def assertStarts(self, *records):
        result = self.start_listeners(*records)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertNotIn(self.cookie.hex().encode(), result.stdout + result.stderr)

    def assertRefused(self, *records):
        result = self.start_listeners(*records)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"DisplayConnectionError", result.stderr)
        self.assertNotIn(self.cookie.hex().encode(), result.stdout + result.stderr)

    def test_exact_record(self):
        self.assertStarts(record(LOCAL, self.host, self.number.encode(), self.cookie))

    def test_local_empty_number(self):
        self.assertStarts(record(LOCAL, self.host, b"", self.cookie))

    def test_wildcard_exact_number(self):
        self.assertStarts(record(WILD, STALE_HOST, self.number.encode(), self.cookie))

    def test_wildcard_empty_number(self):
        self.assertStarts(record(WILD, STALE_HOST, b"", self.cookie))

    def test_mutter_pair_with_stale_hostname(self):
        self.assertStarts(
            record(LOCAL, STALE_HOST, b"", self.cookie),
            record(WILD, STALE_HOST, b"", self.cookie),
        )

    def test_wrong_cookie_is_refused(self):
        self.assertRefused(record(WILD, self.host, b"", secrets.token_bytes(16)))

    def test_wrong_display_number_is_refused(self):
        self.assertRefused(record(WILD, self.host, b"999999", self.cookie))

    def test_wrong_host_is_refused(self):
        self.assertRefused(record(LOCAL, STALE_HOST, self.number.encode(), self.cookie))


if __name__ == "__main__":
    unittest.main()
