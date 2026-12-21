"""Synthetic view lifecycle. The host session is replaced before importing the service."""

import contextlib
import importlib.util
import io
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


def load_file(name):
    path = Path(__file__).resolve().parents[1] / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    with patch.object(sys, "path", sys.path.copy()), patch.dict(sys.modules, {"view_session": Mock()}):
        spec.loader.exec_module(m)
    return m


service = load_file("desktop_service")
setup_view = load_file("setup_view")
TAG = "a" * 32


class HostTest(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        self.session.unlocked.return_value = True
        self.session.spawn.return_value.poll.return_value = None
        self.session.spawn.return_value.stdin = io.BytesIO()
        self.session.rdplogin.return_value = contextlib.nullcontext("synthetic")
        self.clock = Mock(return_value=0)
        for name, obj in [("v", self.session), ("clock", self.clock)]:
            p = patch.object(service, name, obj)
            p.start()
            self.addCleanup(p.stop)
        self.view = service.View()
        self.addCleanup(self.view.stop)

    def start(self):
        self.assertEqual(self.view.handle(TAG, True, False), (202, None))

    def test_stop(self):
        self.assertEqual(self.view.handle(TAG, False, False), (410, None))
        self.start()
        self.assertEqual(self.view.handle("b"*32, True, False), (409, None))
        self.assertEqual(self.view.handle("b"*32, False, True), (204, None))
        self.assertEqual(self.view.tag, TAG)
        self.assertEqual(self.view.handle(TAG, False, True), (204, None))
        self.session.finish.assert_called_once()
        self.assertIsNone(self.view.tag)

    def test_lock(self):
        self.start()
        self.session.unlocked.return_value = False
        self.assertEqual(self.view.handle(TAG, False, False), (423, None))
        self.session.finish.assert_called_once()
        self.session.unlocked.side_effect = TimeoutError
        self.assertEqual(self.view.handle(TAG, True, False), (423, None))
        self.session.spawn.assert_called_once()

    def test_time_limits(self):
        self.start()
        self.assertEqual((self.view.idle, self.view.until), (12, 300))
        self.clock.return_value = 12
        self.view.check()
        self.assertIsNone(self.view.tag)
        self.start()
        self.view.idle = 313
        self.clock.return_value = 312
        self.view.check()
        self.assertIsNone(self.view.tag)

    def test_frame_and_rate(self):
        self.start()
        image = b"\xff\xd8\xffsample\xff\xd9"
        with patch.object(service, "read_exact", side_effect=[struct.pack("!I", len(image)), image]):
            self.assertEqual(self.view.handle(TAG, False, False), (200, image))
            self.assertEqual(self.view.handle(TAG, False, False), (429, None))
            self.assertEqual(self.view.worker.stdin.getvalue(), b"F\n")

    def test_lock_during_frame(self):
        self.start()
        self.session.unlocked.side_effect = [True, True, False]
        image = b"\xff\xd8\xffsample\xff\xd9"
        with patch.object(service, "read_exact", side_effect=[struct.pack("!I", len(image)), image]):
            self.assertEqual(self.view.handle(TAG, False, False), (410, None))
        self.session.finish.assert_called_once()

    def test_setup(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(setup_view.subprocess, "run") as run:
            desktop = Path(tmp) / "desktop"
            hub = Path(tmp) / "hub"
            ip = "100.64.0.20"
            with self.assertRaises(ValueError):
                setup_view.setup("hub", "127.0.0.1", hub)
            self.assertFalse(hub.exists())
            setup_view.setup("desktop", ip, desktop)
            self.assertTrue(any(c.args[0][-2:] == ["view-only", "true"] for c in run.call_args_list))
            for call in run.call_args_list:
                if call.args[0][0] == "gsettings":
                    self.assertEqual(call.kwargs["env"]["GSETTINGS_BACKEND"], "keyfile")
                    self.assertEqual(call.kwargs["env"]["XDG_CONFIG_HOME"], str(desktop/"settings"))
            setup_view.setup("hub", ip, hub)
            self.assertEqual((hub / "host").read_text().strip(), ip)
            with self.assertRaises(FileExistsError):
                setup_view.setup("hub", ip, hub)
