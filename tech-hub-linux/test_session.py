"""Offline proxy/login regression tests for tech-hub-linux."""
import http.server
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.parse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import session  # noqa: E402


class ProxyFixture(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.server.paths.append(self.path)
        ok = self.server.authorized and self.headers.get("Cookie") == "techhub_session=test-session"
        self.send_response(200 if ok else 401)
        self.end_headers()
        self.wfile.write(b"{}")

    def do_POST(self):
        self.server.paths.append(self.path)
        self.server.logins += 1
        payload = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        assert urllib.parse.parse_qs(payload.decode())["token"] == ["fake-human-token"]
        assert self.headers.get("X-Requested-With") == "XMLHttpRequest"
        self.server.authorized = True
        self.send_response(303)
        self.send_header("Location", self.server.location)
        self.send_header("Set-Cookie", "techhub_session=test-session; Path=/; HttpOnly; SameSite=Lax; Max-Age=3600")
        self.end_headers()


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.token = self.root / "human.token"
        self.token.write_text("fake-human-token\n")
        self.token.chmod(0o600)
        self.state = self.root / "state"
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ProxyFixture)
        self.server.logins = 0
        self.server.paths = []
        self.server.authorized = False
        self.server.location = "/ui"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.hub_patch = patch.object(session, "HUB", "http://198.51.100.10:8791")
        self.proxy_patch = patch.object(session, "PROXY", "127.0.0.1:" + str(self.server.server_port))
        self.hub_patch.start()
        self.proxy_patch.start()

    def tearDown(self):
        self.proxy_patch.stop()
        self.hub_patch.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.tmp.cleanup()

    def connect(self):
        return session.connect_session(self.state, self.token)

    def test_first_login_then_restart_reuses_validated_cookie(self):
        cookie, reused = self.connect()
        self.assertFalse(reused)
        self.assertEqual(cookie.name, "techhub_session")
        self.assertEqual((self.state / "session.cookies").stat().st_mode & 0o777, 0o600)
        cookie, reused = self.connect()
        self.assertTrue(reused)
        self.assertEqual(self.server.logins, 1)
        self.assertTrue(all(p.startswith(session.HUB + "/ui/") for p in self.server.paths))

    def test_revoked_session_logs_in_once(self):
        self.connect()
        self.server.authorized = False
        _, reused = self.connect()
        self.assertFalse(reused)
        self.assertEqual(self.server.logins, 2)

    def test_unexpected_redirect_is_not_followed(self):
        self.server.location = "https://example.invalid/leak"
        with self.assertRaises(session.ConnectionFailure):
            self.connect()
        self.assertEqual(len(self.server.paths), 1)
        self.assertFalse((self.state / "session.cookies").exists())

    def test_public_credential_is_refused(self):
        self.token.chmod(0o644)
        with self.assertRaises(session.ConnectionFailure):
            self.connect()
        self.assertEqual(self.server.logins, 0)

    def test_credential_symlink_is_refused(self):
        linked = self.root / "linked.token"
        linked.symlink_to(self.token)
        with self.assertRaises(session.ConnectionFailure):
            session.connect_session(self.state, linked)
        self.assertEqual(self.server.logins, 0)

    def test_proxy_outage_does_not_fall_back(self):
        self.server.shutdown()
        self.server.server_close()
        with self.assertRaises(OSError):
            self.connect()
        self.assertEqual(self.server.paths, [])

    def test_is_hub_url(self):
        self.assertTrue(session.is_hub_url("http://198.51.100.10:8791/ui"))
        self.assertFalse(session.is_hub_url("http://198.51.100.10:9999/ui"))
        self.assertFalse(session.is_hub_url("https://example.invalid/ui"))


if __name__ == "__main__":
    unittest.main()
