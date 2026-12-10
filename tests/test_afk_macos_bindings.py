"""Binding contracts with fake Cocoa objects; native smoke tests are separate."""

import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


def load_macos():
    quartz = ModuleType("Quartz.CoreGraphics")
    for name in (
        "CGEventSourceSecondsSinceLastEventType",
        "CGSessionCopyCurrentDictionary",
        "kCGAnyInputEventType",
        "kCGEventSourceStateHIDSystemState",
    ):
        setattr(quartz, name, Mock())
    spec = importlib.util.spec_from_file_location(
        "aw_watcher_afk._macos_binding_test",
        Path(__file__).parents[1] / "aw_watcher_afk" / "macos.py",
    )
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"Quartz.CoreGraphics": quartz}):
        spec.loader.exec_module(module)
    return module


class ForegroundBindingTests(unittest.TestCase):
    def test_workspace_notifications_are_processed_before_each_read(self):
        macos = load_macos()
        workspace = Mock()
        state = {"active": 100, "pending": 200}
        workspace.frontmostApplication.side_effect = lambda: SimpleNamespace(
            processIdentifier=lambda: state["active"]
        )
        loop = Mock()
        loop.runUntilDate_.side_effect = lambda deadline: state.update(
            active=state["pending"]
        )
        appkit = SimpleNamespace(NSWorkspace=Mock())
        appkit.NSWorkspace.sharedWorkspace.return_value = workspace
        foundation = SimpleNamespace(NSRunLoop=Mock(), NSDate=Mock())
        foundation.NSRunLoop.currentRunLoop.return_value = loop
        with patch.dict(sys.modules, {"AppKit": appkit, "Foundation": foundation}):
            self.assertEqual(macos._foreground_pid(), 200)
            state["pending"] = 300
            self.assertEqual(macos._foreground_pid(), 300)
        self.assertEqual(loop.runUntilDate_.call_count, 2)


class AssertionBindingTests(unittest.TestCase):
    def test_copy_output_ownership_and_cached_loader(self):
        macos = load_macos()
        objc = Mock()
        assertion = {"AssertType": "PreventUserIdleDisplaySleep", "AssertLevel": 1}
        native = Mock(return_value=(0, {"42": [assertion]}))

        def load(bundle, namespace, functions):
            descriptor = functions[0]
            self.assertEqual(descriptor[:2], ("IOPMCopyAssertionsByProcess", b"io^@"))
            self.assertEqual(len(descriptor), 4, "Copy out-parameter needs ownership metadata")
            # PyObjC's functionInfo() rejects a non-str docstring (TypeError on macOS).
            self.assertIsInstance(descriptor[2], str)
            self.assertTrue(descriptor[3]["arguments"][0]["already_cfretained"])
            namespace[descriptor[0]] = native

        objc.loadBundleFunctions.side_effect = load
        with patch.dict(sys.modules, {"objc": objc}):
            self.assertEqual(macos._assertions_by_pid(), {42: [assertion]})
            self.assertEqual(macos._assertions_by_pid(), {42: [assertion]})
        self.assertEqual(objc.loadBundleFunctions.call_count, 1)
        self.assertEqual(native.call_count, 2)


if __name__ == "__main__":
    unittest.main()
