"""X11 must match keys by hardware keycode, not modifier-dependent keysym."""

import os
import sys
import threading
import time
import unittest
import unittest.mock
from types import SimpleNamespace

from aw_watcher_afk.listeners import KeyboardListener


class FakeXorgListener:
    __module__ = "pynput.keyboard._xorg"

    def __init__(self, on_press, on_release):
        self.on_press = on_press
        self.on_release = on_release

    def start(self):
        pass

    def _event_to_key(self, display, event):
        # Model pynput's normal modifier-dependent keysym conversion.
        return SimpleNamespace(vk=event.keysym)

    def emit(self, down, code, keysym):
        event = SimpleNamespace(detail=code, keysym=keysym)
        key = self._event_to_key(None, event)
        (self.on_press if down else self.on_release)(key)


class X11KeyTests(unittest.TestCase):
    def start_listener(self, backend=FakeXorgListener):
        keyboard = SimpleNamespace(
            Listener=backend,
            KeyCode=SimpleNamespace(from_vk=lambda vk: SimpleNamespace(vk=vk)),
        )
        with unittest.mock.patch.dict(
            sys.modules, {"pynput": SimpleNamespace(keyboard=keyboard)}
        ):
            listener = KeyboardListener()
            listener.start()
        return listener

    def test_rollover_release_ends_activity_and_allows_next_press(self):
        # Letters, punctuation and AltGr/dead-key changes all have the same
        # physical identity, even when the press/release keysyms differ.
        for code, before, after in [
            (38, 0x61, 0x41),
            (10, 0x31, 0x21),
            (48, 0xFE51, 0x22),
        ]:
            with self.subTest(code=code):
                listener = self.start_listener()
                listener._listener.emit(True, code, before)
                listener.next_event()
                self.assertTrue(listener.has_new_event())
                listener._listener.emit(False, code, after)
                self.assertFalse(listener.has_new_event())
                listener._listener.emit(True, code, before)
                self.assertEqual(listener.next_event()["presses"], 1)

    def test_rollover_repeat_counts_once_and_distinct_keycodes_stay_separate(self):
        listener = self.start_listener()
        listener._listener.emit(True, 38, 0x61)
        listener._listener.emit(True, 38, 0x41)
        self.assertEqual(listener.next_event()["presses"], 1)
        # Two physical keys may share the same keysym under a custom layout.
        listener._listener.emit(True, 39, 0x41)
        self.assertEqual(listener.next_event()["presses"], 1)
        listener._listener.emit(False, 38, 0x41)
        self.assertTrue(listener.has_new_event())
        listener._listener.emit(False, 39, 0x61)
        self.assertFalse(listener.has_new_event())

    def test_other_backends_keep_their_key_conversion(self):
        class OtherListener(FakeXorgListener):
            __module__ = "pynput.keyboard._win32"

        listener = self.start_listener(OtherListener)
        self.assertIs(type(listener._listener), OtherListener)
        listener._listener.emit(True, 38, 0x61)
        listener._listener.emit(False, 38, 0x61)
        listener.next_event()
        self.assertFalse(listener.has_new_event())


@unittest.skipUnless(
    sys.platform == "linux" and os.environ.get("AW_TEST_X11") == "1",
    "opt-in test: AW_TEST_X11=1 xvfb-run -a python -m unittest discover -s tests -p test_afk_x11_keys.py",
)
class LiveX11KeyTests(unittest.TestCase):
    def test_shift_rollover_through_real_pynput_listener(self):
        from Xlib import X, XK, display
        from Xlib.ext import record
        from Xlib.ext.xtest import fake_input
        from pynput import keyboard

        listener = KeyboardListener()
        recording = threading.Event()
        original_handler = keyboard.Listener._handler

        def record_handler(backend, reply):
            if reply.category == record.StartOfData:
                recording.set()
            return original_handler(backend, reply)

        connection = display.Display()
        letter = connection.keysym_to_keycode(XK.string_to_keysym("a"))
        shift = connection.keysym_to_keycode(XK.string_to_keysym("Shift_L"))

        def send(down, key, presses, held):
            fake_input(connection, X.KeyPress if down else X.KeyRelease, key)
            connection.sync()
            # X sync does not wait for pynput's RECORD callback thread. Wait
            # for both the count and held-key state before sending the next
            # event, without consuming/resetting the aggregate via next_event.
            deadline = time.monotonic() + 3
            while True:
                with listener._held_keys_lock:
                    state = (listener.event_data["presses"], len(listener._held_keys))
                if state == (presses, held):
                    return
                if time.monotonic() >= deadline:
                    self.fail(
                        "Timed out waiting for X11 callbacks: "
                        f"expected {(presses, held)}, got {state} (presses, held)"
                    )
                time.sleep(0.01)

        try:
            # pynput marks itself ready BEFORE enabling RECORD. StartOfData
            # acknowledges the server subscription, so no input is sent early.
            with unittest.mock.patch.object(
                keyboard.Listener, "_handler", record_handler
            ):
                listener.start()
                listener._listener.wait()
                self.assertTrue(recording.wait(10), "X11 RECORD subscription timed out")
            send(True, letter, presses=1, held=1)
            send(True, shift, presses=2, held=2)
            send(False, letter, presses=2, held=1)
            send(False, shift, presses=2, held=0)
            self.assertEqual(listener.next_event()["presses"], 2)
            self.assertFalse(listener.has_new_event())
            for presses in range(1, 4):
                send(True, letter, presses=presses, held=1)
                send(False, letter, presses=presses, held=0)
            self.assertEqual(listener.next_event()["presses"], 3)
            self.assertFalse(listener.has_new_event())
        finally:
            # Release even if an assertion fails, for local X11 test runs.
            fake_input(connection, X.KeyRelease, letter)
            fake_input(connection, X.KeyRelease, shift)
            connection.sync()
            listener.stop()
            listener._listener.join(timeout=3)
            connection.close()


if __name__ == "__main__":
    unittest.main()
